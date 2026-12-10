"""Regression tests for runtime durability, uncertainty and clock-domain hardening."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import logging
import struct
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

import custom_components.nuve_local.runtime.rules as runtime_rules
from custom_components.nuve_local.errors import (
    CommandOutcomeUncertainError,
    ControlNotReadyError,
    ControlStateChangedError,
    PersistenceUnavailableError,
    RuntimeStoppedError,
)
from custom_components.nuve_local.models import NuveMode, NuveState, NuveSystemType
from custom_components.nuve_local.protocol import next_revision
from custom_components.nuve_local.runtime import NuveRuntime, UncertainCommand
from custom_components.nuve_local.runtime.persistence import (
    PersistenceTransactions,
    _consume_task_result,
)
from custom_components.nuve_local.runtime.timers import OneShotTimer
from custom_components.nuve_local.runtime.tracing import RuntimeTracer
from tests.helpers import (
    accept_auto_mode_snapshot,
    accept_partial_settings,
    accept_settings_snapshot,
    attach_memory_persistence,
    ready_runtime,
    settings_upload,
)

SERIAL = "00-000-000000"


def _full_monitor(sample_time: datetime, *, received_at: datetime | None = None, **overrides: Any):
    values: dict[str, Any] = {
        "available": True,
        "last_seen": received_at or sample_time,
        "sample_time": sample_time,
        "monitor_is_sync": True,
        "current_temperature": 21.2,
        "target_temperature": 21.5,
        "target_humidity": 40.0,
        "auto_temperature_low": 19.0,
        "auto_temperature_high": 23.0,
        "system_type": NuveSystemType.HEAT_PUMP,
        "mode": NuveMode.HEAT,
        "schedule_type": 9,
        "records_received": 1,
    }
    values.update(overrides)
    return NuveState(**values)


def _float32(value: float) -> float:
    return struct.unpack("<f", struct.pack("<f", value))[0]


# --- PersistenceTransactions -------------------------------------------------


def _coordinator(
    listener: Any = None,
) -> tuple[PersistenceTransactions, list[None]]:
    faults: list[None] = []
    coordinator = PersistenceTransactions(
        tracer=RuntimeTracer(), on_fault=lambda: faults.append(None), listener=listener
    )
    return coordinator, faults


def _results(coordinator: PersistenceTransactions) -> list[Any]:
    return [event["result"] for event in coordinator.tracer.sanitized()]


def test_missing_persistence_listener_latches_fault() -> None:
    async def scenario() -> None:
        coordinator, faults = _coordinator()
        with pytest.raises(PersistenceUnavailableError):
            await coordinator.persist_candidate({}, family="settings")
        assert coordinator.fault_latched is True
        assert coordinator.healthy is False
        assert faults == [None]
        assert _results(coordinator)[-1] == "unavailable"

    asyncio.run(scenario())


def test_latched_coordinator_refuses_new_transactions() -> None:
    async def scenario() -> None:
        calls: list[dict[str, Any]] = []

        async def listener(candidate: dict[str, Any]) -> None:
            calls.append(candidate)

        coordinator, _ = _coordinator(listener)
        coordinator.latch_fault()
        with pytest.raises(PersistenceUnavailableError):
            await coordinator.persist_and_commit({}, lambda: None, family=None)
        assert calls == []

    asyncio.run(scenario())


def _gated_listener(
    *, outcome: Callable[[], None] = lambda: None
) -> tuple[Any, asyncio.Event, asyncio.Event]:
    gate = asyncio.Event()
    started = asyncio.Event()

    async def listener(candidate: dict[str, Any]) -> None:
        started.set()
        await gate.wait()
        outcome()

    return listener, gate, started


def test_outer_cancel_waits_for_the_durable_write_then_commits() -> None:
    async def scenario() -> None:
        listener, gate, started = _gated_listener()
        coordinator, faults = _coordinator(listener)
        committed: list[bool] = []
        caller = asyncio.create_task(
            coordinator.persist_and_commit(
                {"a": 1}, lambda: committed.append(True), family="settings"
            )
        )
        await started.wait()
        caller.cancel()
        await asyncio.sleep(0)
        assert not caller.done()

        gate.set()
        with pytest.raises(asyncio.CancelledError):
            await caller
        assert committed == [True]
        assert coordinator.healthy is True
        assert coordinator.fault_latched is False
        assert faults == []
        assert "committed_after_cancel" in _results(coordinator)

    asyncio.run(scenario())


def test_repeated_cancel_latches_and_propagates_cancellation(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def fail_late() -> None:
        raise OSError("synthetic late write failure")

    async def scenario() -> None:
        listener, gate, started = _gated_listener(outcome=fail_late)
        coordinator, faults = _coordinator(listener)
        committed: list[bool] = []
        caller = asyncio.create_task(
            coordinator.persist_and_commit({}, lambda: committed.append(True), family="auto")
        )
        await started.wait()
        caller.cancel()
        await asyncio.sleep(0)
        caller.cancel()
        await asyncio.sleep(0)

        # The caller's own cancellation propagates; it is not disguised as a
        # storage error, and the unknown durable outcome is never committed.
        with pytest.raises(asyncio.CancelledError):
            await caller
        assert committed == []
        assert coordinator.fault_latched is True
        assert faults == [None]
        assert _results(coordinator)[-1] == "cancelled"

        # The abandoned write still finishes; its failure is retrieved and logged.
        gate.set()
        for _ in range(3):
            await asyncio.sleep(0)
        assert "finished after its caller was cancelled (OSError)" in caplog.text

    with caplog.at_level(logging.ERROR):
        asyncio.run(scenario())


def test_outer_cancel_then_write_failure_raises_persistence_error() -> None:
    def fail() -> None:
        raise OSError("synthetic write failure")

    async def scenario() -> None:
        listener, gate, started = _gated_listener(outcome=fail)
        coordinator, faults = _coordinator(listener)
        committed: list[bool] = []
        caller = asyncio.create_task(
            coordinator.persist_and_commit({}, lambda: committed.append(True), family="settings")
        )
        await started.wait()
        caller.cancel()
        await asyncio.sleep(0)
        gate.set()
        with pytest.raises(PersistenceUnavailableError):
            await caller
        assert committed == []
        assert coordinator.fault_latched is True
        assert faults == [None]
        assert _results(coordinator)[-1] == "failed"

    asyncio.run(scenario())


@pytest.mark.parametrize("write_fails", [False, True])
def test_second_cancel_in_the_write_completion_turn_uses_the_write_result(
    write_fails: bool,
) -> None:
    async def scenario() -> None:
        caller_ref: list[asyncio.Task[None]] = []

        def cancel_caller_then_finish() -> None:
            # Cancel the caller in the same loop turn the write completes.
            caller_ref[0].cancel()
            if write_fails:
                raise OSError("synthetic same-turn failure")

        listener, gate, started = _gated_listener(outcome=cancel_caller_then_finish)
        coordinator, _ = _coordinator(listener)
        committed: list[bool] = []
        caller = asyncio.create_task(
            coordinator.persist_and_commit({}, lambda: committed.append(True), family=None)
        )
        caller_ref.append(caller)
        await started.wait()
        caller.cancel()
        await asyncio.sleep(0)
        gate.set()

        if write_fails:
            with pytest.raises(PersistenceUnavailableError):
                await caller
            assert committed == []
            assert coordinator.fault_latched is True
        else:
            with pytest.raises(asyncio.CancelledError):
                await caller
            assert committed == [True]
            assert coordinator.fault_latched is False
            assert "committed_after_cancel" in _results(coordinator)

    asyncio.run(scenario())


def test_cancelled_write_task_latches_fault() -> None:
    async def scenario() -> None:
        async def listener(candidate: dict[str, Any]) -> None:
            raise asyncio.CancelledError

        coordinator, faults = _coordinator(listener)
        committed: list[bool] = []
        with pytest.raises(PersistenceUnavailableError):
            await coordinator.persist_and_commit({}, lambda: committed.append(True), family=None)
        assert committed == []
        assert coordinator.fault_latched is True
        assert faults == [None]
        assert _results(coordinator)[-1] == "cancelled"

    asyncio.run(scenario())


def test_commit_failure_after_durable_write_latches_logs_and_traces(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        async def listener(candidate: dict[str, Any]) -> None:
            return None

        def commit() -> None:
            raise RuntimeError("synthetic commit failure")

        coordinator, faults = _coordinator(listener)
        with pytest.raises(PersistenceUnavailableError):
            await coordinator.persist_and_commit({}, commit, family="auto")
        assert coordinator.fault_latched is True
        assert coordinator.healthy is False
        assert faults == [None]
        assert _results(coordinator)[-1] == "commit_failed"

    with caplog.at_level(logging.ERROR):
        asyncio.run(scenario())
    assert "could not be applied (RuntimeError)" in caplog.text


def test_abandoned_cancelled_write_is_consumed_silently() -> None:
    async def scenario() -> None:
        task = asyncio.create_task(asyncio.sleep(60))
        await asyncio.sleep(0)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        _consume_task_result(task)

    asyncio.run(scenario())


# --- OneShotTimer -----------------------------------------------------------


def test_fired_timer_forgets_only_its_own_handle() -> None:
    async def scenario() -> None:
        timer = OneShotTimer()
        fired: list[str] = []

        def first() -> None:
            fired.append("first")
            # Re-arming from inside the callback must survive the firing.
            timer.start(60, lambda: fired.append("second"))

        timer.start(0, first)
        assert timer.scheduled
        await asyncio.sleep(0.01)
        assert fired == ["first"]
        assert timer.scheduled
        timer.cancel()
        assert not timer.scheduled

    asyncio.run(scenario())


# --- Bootstrap journal --------------------------------------------------------


def _bootstrap_runtime() -> NuveRuntime:
    return NuveRuntime(
        serial=SERIAL,
        paired=True,
        state=NuveState(available=True),
        bootstrap_firmware_version="1.5.7.4",
        bootstrap_technician_url="https://contractor.invalid/preserved",
        bootstrap_metadata_confirmed=True,
        bootstrap_no_update_confirmed=True,
    )


def _expired_bootstrap_journal() -> dict[str, Any]:
    armed_at = datetime.now(UTC) - timedelta(hours=2)
    return {
        "bootstrap": {
            "revision": "2026-01-01 00:00:00",
            "armed_at": armed_at,
            "expires_at": armed_at + timedelta(minutes=10),
            "settings_served": False,
            "auto_served": False,
        }
    }


def test_restored_expired_journal_expires_only_once_the_listener_exists() -> None:
    async def scenario() -> None:
        runtime = _bootstrap_runtime()
        runtime.async_restore_persistent_baselines(_expired_bootstrap_journal())
        # Restore precedes listener registration: nothing may try to persist yet.
        assert runtime.bootstrap_armed_until is not None
        assert runtime.persistence_fault_latched is False
        for _ in range(3):
            await asyncio.sleep(0)
        assert runtime.persistence_fault_latched is False

        saved = attach_memory_persistence(runtime)
        await asyncio.sleep(0.01)
        assert runtime.bootstrap_armed_until is None
        assert runtime.bootstrap_status == "idle"
        assert saved
        assert "bootstrap" not in saved[-1]
        assert runtime.persistence_fault_latched is False
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_bootstrap_expiry_persistence_failure_is_contained(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        runtime = _bootstrap_runtime()
        runtime.async_restore_persistent_baselines(_expired_bootstrap_journal())

        async def failing(candidate: dict[str, Any]) -> None:
            raise OSError("synthetic disk failure")

        runtime.async_set_persistence_listener(failing)
        await asyncio.sleep(0.01)
        assert runtime.persistence_fault_latched is True
        await runtime.async_shutdown()

    with caplog.at_level(logging.WARNING):
        asyncio.run(scenario())
    assert "bootstrap journal expiry could not be persisted" in caplog.text


_SERVE_GATE_MUTATIONS: list[tuple[str, object]] = [
    ("bootstrap_metadata_confirmed", False),
    ("bootstrap_no_update_confirmed", False),
    ("bootstrap_firmware_version", "9.9.9"),
    ("bootstrap_technician_url", None),
]


async def _armed_bootstrap_runtime() -> tuple[NuveRuntime, datetime]:
    runtime = _bootstrap_runtime()
    attach_memory_persistence(runtime)
    now = datetime.now(UTC)
    runtime.last_monitor_upload = now
    runtime.state = NuveState(available=True, last_seen=now, sample_time=now, records_received=1)
    await runtime.async_arm_baseline_bootstrap(armed_at=now)
    return runtime, now


@pytest.mark.parametrize(("attribute", "value"), _SERVE_GATE_MUTATIONS)
def test_armed_settings_trap_rechecks_static_preconditions(attribute: str, value: object) -> None:
    async def scenario() -> None:
        runtime, now = await _armed_bootstrap_runtime()
        setattr(runtime, attribute, value)
        assert await runtime.async_get_settings_response(requested_at=now) == {}
        assert runtime.bootstrap_settings_served is False
        await runtime.async_shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize(("attribute", "value"), _SERVE_GATE_MUTATIONS)
def test_auto_companion_rechecks_static_preconditions(attribute: str, value: object) -> None:
    async def scenario() -> None:
        runtime, now = await _armed_bootstrap_runtime()
        settings = await runtime.async_get_settings_response(requested_at=now)
        assert settings["setting"]["last_update"] == runtime.bootstrap_revision
        setattr(runtime, attribute, value)
        assert await runtime.async_get_auto_mode_response(requested_at=now) == {}
        assert runtime.bootstrap_auto_served is False
        await runtime.async_shutdown()

    asyncio.run(scenario())


# --- Command lifecycle and uncertainty ---------------------------------------


def test_double_cancelled_waiter_still_releases_the_single_flight_slot() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime(timeout=5)
        command = asyncio.create_task(runtime.async_request_settings_change({"temp": 22.0}))
        await asyncio.sleep(0)
        assert runtime._pending_command is not None

        # Hold the coordinator lock so the release has to wait for it.
        await runtime._persistence.lock.acquire()
        command.cancel()
        await asyncio.sleep(0)
        command.cancel()
        with pytest.raises(asyncio.CancelledError):
            await command
        assert runtime._pending_command is not None

        runtime._persistence.lock.release()
        await asyncio.sleep(0.01)
        assert runtime._pending_command is None
        await runtime.async_shutdown()

    asyncio.run(scenario())


# --- Confirmation at the production 30 s clock-skew margin ----------------------


def _monitor(at: datetime, **fields: Any) -> NuveState:
    return NuveState(available=True, last_seen=at, sample_time=at, records_received=1, **fields)


async def _deliver(runtime: NuveRuntime, operation: Any) -> asyncio.Task[None]:
    assert runtime_rules.MONITOR_FUTURE_SKEW_SECONDS == 30  # never patched here
    command = asyncio.create_task(operation)
    await asyncio.sleep(0)
    pending = runtime._pending_command
    assert pending is not None
    if pending.kind == "settings":
        await runtime.async_get_settings_response(requested_at=datetime.now(UTC))
    else:
        await runtime.async_get_auto_mode_response(requested_at=datetime.now(UTC))
    assert pending.delivered and pending.delivered_at is not None
    await asyncio.sleep(0.002)
    return command


def _settings_echo(runtime: NuveRuntime, **changes: Any) -> dict[str, Any]:
    upload = copy.deepcopy(runtime.settings_snapshot)
    assert upload is not None
    upload.update(changes)
    return upload


def test_settings_echo_then_monitor_confirms_at_real_skew() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime(timeout=5)
        command = await _deliver(runtime, runtime.async_request_settings_change({"temp": 22.0}))

        accept_settings_snapshot(
            runtime, _settings_echo(runtime, temp=22.0), received_at=datetime.now(UTC)
        )
        assert not command.done()
        await asyncio.sleep(0.002)
        # Same device second as delivery: inside the 30 s skew window.
        await runtime.async_process_monitor_state(
            _monitor(datetime.now(UTC), target_temperature=22.0)
        )
        await command
        assert runtime.uncertain_command is None
        assert runtime.settings_snapshot is not None and runtime.settings_snapshot["temp"] == 22.0
        assert runtime.control_ready is True
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_settings_monitor_then_echo_confirms_at_real_skew() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime(timeout=5)
        command = await _deliver(runtime, runtime.async_request_settings_change({"temp": 22.0}))
        pending = runtime._pending_command
        assert pending is not None

        await runtime.async_process_monitor_state(
            _monitor(datetime.now(UTC), target_temperature=22.0)
        )
        assert not command.done()
        assert pending.matching_monitor_received_at is not None
        # The baseline still holds the pre-command value until confirmation.
        assert runtime.settings_snapshot is not None and runtime.settings_snapshot["temp"] == 21.5

        await asyncio.sleep(0.002)
        received_at = datetime.now(UTC)
        echo = _settings_echo(runtime, temp=22.0)
        _, candidate = runtime.prepare_settings_snapshot(echo, received_at=received_at)
        assert "uncertain_command" not in candidate
        assert candidate["live_data_command_time"] == pending.revision
        accept_settings_snapshot(runtime, echo, received_at=received_at)
        await command
        assert runtime.uncertain_command is None
        assert runtime.live_data_command_time == pending.revision
        assert runtime.state.target_temperature == 22.0
        assert runtime.authoritative_control_monitor_seen is True
        assert runtime.control_ready is True
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_auto_monitor_then_echo_confirms_at_real_skew() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime(timeout=5)
        command = await _deliver(
            runtime, runtime.async_request_auto_mode_change({"auto_temp_low": 20.0})
        )
        await runtime.async_process_monitor_state(
            _monitor(datetime.now(UTC), auto_temperature_low=20.0, auto_temperature_high=23.0)
        )
        assert not command.done()

        await asyncio.sleep(0.002)
        received_at = datetime.now(UTC)
        upload = {"auto_temp_low": 20.0, "auto_temp_high": 23.0, "is_active": False}
        upload["mode"] = "heating"
        _, candidate = runtime.prepare_auto_mode_snapshot(upload, received_at=received_at)
        assert "uncertain_command" not in candidate
        accept_auto_mode_snapshot(runtime, upload, received_at=received_at)
        await command
        assert runtime.uncertain_command is None
        assert runtime.auto_mode_snapshot == {"auto_temp_low": 20.0, "auto_temp_high": 23.0}
        assert runtime.control_ready is True
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_auto_echo_then_monitor_confirms_at_real_skew() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime(timeout=5)
        command = await _deliver(
            runtime, runtime.async_request_auto_mode_change({"auto_temp_high": 24.0})
        )
        upload = {"auto_temp_low": 19.0, "auto_temp_high": 24.0, "is_active": False}
        upload["mode"] = "heating"
        accept_auto_mode_snapshot(runtime, upload, received_at=datetime.now(UTC))
        assert not command.done()
        await asyncio.sleep(0.002)
        await runtime.async_process_monitor_state(
            _monitor(datetime.now(UTC), auto_temperature_high=24.0)
        )
        await command
        assert runtime.uncertain_command is None
        assert runtime.control_ready is True
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_contradicted_same_second_monitor_does_not_confirm_with_a_later_echo() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime(timeout=0.2)
        command = await _deliver(runtime, runtime.async_request_settings_change({"temp": 22.0}))
        pending = runtime._pending_command
        assert pending is not None
        await runtime.async_process_monitor_state(
            _monitor(datetime.now(UTC), target_temperature=22.0)
        )
        await asyncio.sleep(0.002)
        # A schedule or local edit moved it back before the echo arrived.
        await runtime.async_process_monitor_state(
            _monitor(datetime.now(UTC), target_temperature=21.5)
        )
        assert pending.matching_monitor_received_at is None
        await asyncio.sleep(0.002)
        accept_settings_snapshot(
            runtime, _settings_echo(runtime, temp=22.0), received_at=datetime.now(UTC)
        )
        with pytest.raises(CommandOutcomeUncertainError):
            await command
        assert runtime.uncertain_command is not None
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_monitor_before_delivery_second_is_never_remembered() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime(timeout=0.2)
        command = await _deliver(runtime, runtime.async_request_settings_change({"temp": 22.0}))
        pending = runtime._pending_command
        assert pending is not None and pending.delivered_at is not None
        # Received after delivery, but sampled in an earlier device second.
        earlier = pending.delivered_at.replace(microsecond=0) - timedelta(seconds=1)
        runtime.state = replace(runtime.state, sample_time=earlier - timedelta(seconds=1))
        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=datetime.now(UTC),
                sample_time=earlier,
                target_temperature=22.0,
                records_received=1,
            )
        )
        assert pending.matching_monitor_received_at is None
        accept_settings_snapshot(
            runtime, _settings_echo(runtime, temp=22.0), received_at=datetime.now(UTC)
        )
        with pytest.raises(CommandOutcomeUncertainError):
            await command
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_uncertain_setpoint_drives_a_fresh_full_monitor_instead_of_a_stale_echo() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime(timeout=0.05)
        now = datetime.now(UTC)
        delivered_at = now - timedelta(seconds=40)
        command = asyncio.create_task(runtime.async_request_settings_change({"temp": 22.0}))
        await asyncio.sleep(0)
        await runtime.async_get_settings_response(requested_at=delivered_at)
        with pytest.raises(CommandOutcomeUncertainError):
            await command
        uncertain = runtime.uncertain_command
        assert uncertain is not None and uncertain.delivered_at == delivered_at
        stale_command_time = runtime.live_data_command_time

        # Inside the skew window the non-reverting uncertain echo is kept.
        early = await runtime.async_get_settings_response(
            requested_at=delivered_at + timedelta(seconds=10)
        )
        assert early["setting"]["command_time"] == stale_command_time

        # Past it, cycle the non-applying reset/wake pair instead of repeating
        # the already-run push_live_data pair the firmware ignores.
        reset = await runtime.async_get_settings_response(requested_at=datetime.now(UTC))
        assert "temp" not in reset and "command" not in reset["setting"]
        assert await runtime.async_get_auto_mode_response(requested_at=datetime.now(UTC))
        wake = await runtime.async_get_settings_response(requested_at=datetime.now(UTC))
        assert "temp" not in wake
        assert wake["setting"]["command"] == "push_live_data"
        assert wake["setting"]["command_time"] not in (stale_command_time, None)
        assert runtime.uncertain_command is not None

        # The resulting full snapshot resolves the uncertainty.
        await runtime.async_process_monitor_state(
            _full_monitor(datetime.now(UTC), target_temperature=22.0)
        )
        assert runtime.uncertain_command is None
        canonical = await runtime.async_get_settings_response(requested_at=datetime.now(UTC))
        assert canonical["temp"] == 22.0
        assert runtime.control_ready is True
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_uncertain_auto_command_drives_the_reset_wake_resync_cycle() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime(timeout=0.05, mode_id=NuveMode.AUTO)
        delivered_at = datetime.now(UTC) - timedelta(seconds=40)
        command = asyncio.create_task(
            runtime.async_request_auto_mode_change({"auto_temp_low": 20.0})
        )
        await asyncio.sleep(0)
        delivered = await runtime.async_get_auto_mode_response(requested_at=delivered_at)
        assert delivered["auto_temp_low"] == 20.0
        with pytest.raises(CommandOutcomeUncertainError):
            await command
        uncertain = runtime.uncertain_command
        assert uncertain is not None and uncertain.kind == "auto"
        assert uncertain.delivered_at == delivered_at

        def supplies_no_bounds(response: dict[str, Any]) -> bool:
            return response["auto_temp_low"] == {} and response["auto_temp_high"] == {}

        # Inside the skew window the Settings poll stays the canonical echo and
        # the chained Auto fetch succeeds without supplying (reverting) bounds.
        inside = delivered_at + timedelta(seconds=10)
        early = await runtime.async_get_settings_response(requested_at=inside)
        assert "temp" in early
        assert supplies_no_bounds(await runtime.async_get_auto_mode_response(requested_at=inside))

        # Past it, Settings polls cycle the non-applying reset/wake pair, each
        # wake with a fresh command_time, until a full monitor snapshot arrives.
        wake_times: list[str] = []
        for _ in range(2):
            reset = await runtime.async_get_settings_response(requested_at=datetime.now(UTC))
            assert "temp" not in reset and "command" not in reset["setting"]
            assert supplies_no_bounds(
                await runtime.async_get_auto_mode_response(requested_at=datetime.now(UTC))
            )
            wake = await runtime.async_get_settings_response(requested_at=datetime.now(UTC))
            assert "temp" not in wake
            assert wake["setting"]["command"] == "push_live_data"
            wake_times.append(wake["setting"]["command_time"])
            assert supplies_no_bounds(
                await runtime.async_get_auto_mode_response(requested_at=datetime.now(UTC))
            )
        assert wake_times[1] > wake_times[0]
        assert runtime.uncertain_command is not None
        assert runtime.control_ready is False

        # The resulting full snapshot resolves the uncertainty from device evidence.
        await runtime.async_process_monitor_state(
            _full_monitor(datetime.now(UTC), mode=NuveMode.AUTO, auto_temperature_low=20.0)
        )
        assert runtime.uncertain_command is None
        canonical = await runtime.async_get_auto_mode_response(requested_at=datetime.now(UTC))
        assert canonical["auto_temp_low"] == 20.0
        assert canonical["auto_temp_high"] == 23.0
        settings = await runtime.async_get_settings_response(requested_at=datetime.now(UTC))
        assert "temp" in settings
        assert runtime.control_ready is True
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_uncertain_fan_command_keeps_the_upload_provoking_echo() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        runtime.uncertain_command = UncertainCommand(
            kind="settings",
            desired={"fan": {"mode": 1, "workingPerHour": 40}},
            delivered_at=datetime.now(UTC) - timedelta(minutes=5),
            revision=runtime.settings_revision,
            prior_revision=runtime.settings_revision,
        )
        response = await runtime.async_get_settings_response(requested_at=datetime.now(UTC))
        # Fan state is not in monitor telemetry; only the full upload resolves it.
        assert "temp" in response
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_reset_is_always_followed_by_its_wake() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        runtime._monitor_resync_next = "wake"  # a reset was served last
        wake = await runtime.async_get_settings_response(requested_at=datetime.now(UTC))
        assert wake["setting"]["command"] == "push_live_data"
        assert "temp" not in wake
        canonical = await runtime.async_get_settings_response(requested_at=datetime.now(UTC))
        assert "temp" in canonical
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_partial_push_echoing_a_delivered_display_command_keeps_monitor_authority() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime(timeout=5)
        prior_upload = runtime.last_settings_upload
        command = await _deliver(
            runtime, runtime.async_request_settings_change({"backlight": {"value": 0.5}})
        )
        pending = runtime._pending_command
        assert pending is not None
        snapshot = runtime.settings_snapshot
        assert snapshot is not None
        push = {**copy.deepcopy(snapshot["settings"]), "sn": runtime.serial}
        push["backlight"] = copy.deepcopy(pending.desired["backlight"])
        accept_partial_settings(runtime, "settings", push, received_at=datetime.now(UTC))
        assert runtime.authoritative_control_monitor_seen is True
        assert runtime.last_settings_upload == prior_upload
        assert not command.done()  # a partial push is not the confirming upload

        await asyncio.sleep(0.002)
        full = copy.deepcopy(runtime.settings_snapshot)
        assert full is not None
        accept_settings_snapshot(runtime, full, received_at=datetime.now(UTC))
        await command
        assert runtime.control_ready is True

        # A push that differs from the command still revokes authority.
        command = await _deliver(
            runtime, runtime.async_request_settings_change({"backlight": {"value": 0.25}})
        )
        changed_push = {**copy.deepcopy(snapshot["settings"]), "sn": runtime.serial}
        changed_push["backlight"] = {**pending.desired["backlight"], "value": 0.3}
        changed_at = datetime.now(UTC)
        accept_partial_settings(runtime, "settings", changed_push, received_at=changed_at)
        assert runtime.authoritative_control_monitor_seen is False
        assert runtime.last_settings_upload == changed_at
        await runtime.async_shutdown()
        with pytest.raises(RuntimeStoppedError):
            await command

    asyncio.run(scenario())


@pytest.mark.parametrize("monitor_first", [True, False])
def test_resealed_recovery_marker_needs_settings_upload_and_full_monitor(
    monitor_first: bool,
) -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        saved = attach_memory_persistence(runtime)
        runtime.async_restore_persistent_baselines(
            {**runtime.persistent_baselines(), "recovery_resync_required": True}
        )
        assert runtime.recovery_resync_required is True
        assert runtime.persistence_fault_latched is False
        assert runtime.control_authority_block_reason == "recovery_resync_required"
        assert runtime.persistent_baselines()["recovery_resync_required"] is True
        with pytest.raises(ControlNotReadyError):
            await runtime.async_request_settings_change({"temp": 22.0})

        async def full_monitor() -> None:
            await asyncio.sleep(0.002)
            await runtime.async_process_monitor_state(_full_monitor(datetime.now(UTC)))

        async def settings_upload_() -> None:
            await asyncio.sleep(0.002)
            upload = copy.deepcopy(runtime.settings_snapshot)
            assert upload is not None
            received_at = datetime.now(UTC)
            revision, candidate = runtime.prepare_settings_snapshot(upload, received_at=received_at)
            assert ("recovery_resync_required" in candidate) is (not monitor_first)
            await runtime.async_persist_and_commit(
                candidate,
                lambda: runtime.async_accept_settings_snapshot(
                    upload, received_at=received_at, prepared_revision=revision
                ),
            )

        first, second = (
            (full_monitor, settings_upload_) if monitor_first else (settings_upload_, full_monitor)
        )
        await first()
        assert runtime.recovery_resync_required is True
        assert runtime.control_authority_block_reason == "recovery_resync_required"
        await second()
        assert runtime.recovery_resync_required is False
        assert "recovery_resync_required" not in saved[-1]
        assert runtime.control_ready is True
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_unsent_journal_is_refreshed_before_a_later_send() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime(timeout=5)
        saved = attach_memory_persistence(runtime)
        command = asyncio.create_task(runtime.async_request_settings_change({"temp": 22.0}))
        await asyncio.sleep(0)
        pending = runtime._pending_command
        assert pending is not None
        # A prior request journaled the write-ahead record and was cancelled
        # before writing any body: delivered, but with no delivery boundary.
        async with runtime.persistence_lock:
            await runtime._async_journal_delivery(pending, requested_at=datetime.now(UTC))
        stale = runtime.uncertain_command
        assert stale is not None and pending.delivered and pending.delivered_at is None
        runtime.uncertain_command = replace(
            stale, journaled_at=datetime.now(UTC) - timedelta(minutes=10)
        )

        poll_started = datetime.now(UTC)
        sent: list[dict[str, Any]] = []

        async def sender(body: dict[str, Any]) -> None:
            # By the time any byte is written, the journal is durably current.
            journal = runtime.uncertain_command
            assert journal is not None and journal.journaled_at is not None
            assert journal.journaled_at >= poll_started
            assert (
                saved[-1]["uncertain_command"]["journaled_at"] == journal.journaled_at.isoformat()
            )
            assert saved[-1]["uncertain_command"]["revision"] == pending.revision
            sent.append(body)

        await runtime.async_get_settings_response(requested_at=poll_started, response_sender=sender)
        assert sent and sent[0]["temp"] == 22.0
        assert pending.delivered_at is not None
        await runtime.async_shutdown()
        with pytest.raises(RuntimeStoppedError):
            await command

    asyncio.run(scenario())


def test_timeout_then_cancel_still_releases_the_single_flight_slot() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime(timeout=0.01)
        command = asyncio.create_task(runtime.async_request_settings_change({"temp": 22.0}))
        await asyncio.sleep(0)
        assert runtime._pending_command is not None

        # Hold the coordinator lock across the timeout, so the timed-out waiter
        # is blocked in its release when it is cancelled.
        await runtime._persistence.lock.acquire()
        await asyncio.sleep(0.05)
        assert not command.done()
        command.cancel()
        with pytest.raises(asyncio.CancelledError):
            await command
        assert runtime._pending_command is not None

        runtime._persistence.lock.release()
        await asyncio.sleep(0.01)
        assert runtime._pending_command is None
        assert runtime.control_ready is True
        await runtime.async_shutdown()

    asyncio.run(scenario())


def _journal(
    runtime: NuveRuntime,
    desired: dict[str, Any],
    *,
    journaled_at: datetime | None,
    delivered_at: datetime | None = None,
    kind: str = "settings",
    prior_revision: str | None = "use-current",
) -> UncertainCommand:
    current = runtime.settings_revision if kind == "settings" else runtime.auto_mode_revision
    assert current is not None
    prior = current if prior_revision == "use-current" else prior_revision
    uncertain = UncertainCommand(
        kind=kind,  # type: ignore[arg-type]
        desired=desired,
        delivered_at=delivered_at,
        revision=next_revision(current, now=datetime.now(UTC)),
        journaled_at=journaled_at,
        prior_revision=prior,
    )
    runtime.uncertain_command = uncertain
    return uncertain


@pytest.mark.parametrize(("journal_age", "cleared"), [(10, False), (60, True)])
def test_unsent_journal_resolves_from_monitor_only_after_its_horizon(
    journal_age: int, cleared: bool
) -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        now = datetime.now(UTC)
        _journal(runtime, {"temp": 22.0}, journaled_at=now - timedelta(seconds=journal_age))

        await runtime.async_process_monitor_state(_full_monitor(now))
        assert (runtime.uncertain_command is None) is cleared
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_journal_without_any_boundary_never_resolves_from_monitor() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        _journal(runtime, {"temp": 22.0}, journaled_at=None)
        await runtime.async_process_monitor_state(_full_monitor(datetime.now(UTC)))
        assert runtime.uncertain_command is not None
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_unsent_fan_journal_resolves_from_an_upload_after_its_horizon() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        journaled_at = datetime.now(UTC)
        desired_fan = {"mode": 1, "workingPerHour": 40}
        _journal(runtime, {"fan": desired_fan}, journaled_at=journaled_at)
        upload = settings_upload(SERIAL)
        upload["fan"] = desired_fan

        early = journaled_at + timedelta(seconds=10)
        _, candidate = runtime.prepare_settings_snapshot(upload, received_at=early)
        assert "uncertain_command" in candidate
        accept_settings_snapshot(runtime, upload, received_at=early)
        assert runtime.uncertain_command is not None

        late = journaled_at + timedelta(seconds=21)
        _, candidate = runtime.prepare_settings_snapshot(upload, received_at=late)
        assert "uncertain_command" not in candidate
        accept_settings_snapshot(runtime, upload, received_at=late)
        assert runtime.uncertain_command is None
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_restored_write_ahead_journal_keeps_its_horizon() -> None:
    async def scenario() -> None:
        source = await ready_runtime()
        persisted = source.persistent_baselines()
        journaled_at = datetime.now(UTC) - timedelta(minutes=5)
        persisted["uncertain_command"] = {
            "kind": "settings",
            "desired": {"temp": 22.0},
            "delivered_at": None,
            "revision": "2026-08-09 03:00:00",
            "journaled_at": journaled_at,
            "prior_revision": source.settings_revision,
        }
        restored = NuveRuntime(serial=SERIAL, paired=True)
        restored.async_restore_persistent_baselines(persisted)
        attach_memory_persistence(restored)
        uncertain = restored.uncertain_command
        assert uncertain is not None
        assert uncertain.journaled_at == journaled_at
        assert uncertain.prior_revision == source.settings_revision
        assert uncertain.evidence_boundary() == journaled_at + timedelta(seconds=20)

        await restored.async_process_monitor_state(_full_monitor(datetime.now(UTC)))
        assert restored.uncertain_command is None
        await source.async_shutdown()
        await restored.async_shutdown()

    asyncio.run(scenario())


def test_post_send_persistence_failure_resolves_the_caller_immediately() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime(timeout=30)
        original = runtime._persistence.listener
        assert original is not None
        writes = 0

        async def flaky(candidate: dict[str, Any]) -> None:
            nonlocal writes
            writes += 1
            if writes == 2:
                raise OSError("synthetic delivery-boundary failure")
            await original(candidate)

        runtime._persistence.listener = flaky
        command = asyncio.create_task(runtime.async_request_settings_change({"temp": 22.0}))
        await asyncio.sleep(0)

        sent: list[dict[str, Any]] = []

        async def sender(body: dict[str, Any]) -> None:
            sent.append(body)

        with pytest.raises(PersistenceUnavailableError):
            await runtime.async_get_settings_response(
                requested_at=datetime.now(UTC), response_sender=sender
            )
        assert sent and sent[0]["temp"] == 22.0
        with pytest.raises(CommandOutcomeUncertainError):
            await asyncio.wait_for(command, timeout=1)
        assert runtime.persistence_fault_latched is True
        await runtime.async_shutdown()

    asyncio.run(scenario())


# --- Canonical polls while an outcome is uncertain ------------------------------


def test_uncertain_settings_echo_stays_at_the_pre_command_revision() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        prior = runtime.settings_revision
        assert prior is not None
        _journal(runtime, {"temp": 22.0}, journaled_at=None, delivered_at=datetime.now(UTC))

        # An unchanged preference push still bumps the family revision.
        assert runtime.settings_snapshot is not None
        unchanged = copy.deepcopy(runtime.settings_snapshot["settings"])
        later = datetime.now(UTC) + timedelta(seconds=2)
        revision, _, full = runtime.prepare_partial_settings(
            "settings", unchanged, received_at=later
        )
        runtime.async_accept_partial_settings(full, prepared_revision=revision, received_at=later)
        assert runtime.settings_revision is not None
        assert runtime.settings_revision > prior
        assert runtime.authoritative_control_monitor_seen is True

        response = await runtime.async_get_settings_response(requested_at=datetime.now(UTC))
        assert response["setting"]["last_update"] == prior
        assert response["temp"] == 21.5
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_legacy_uncertain_settings_journal_echoes_without_desired_state() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        _journal(
            runtime,
            {"temp": 22.0},
            journaled_at=None,
            delivered_at=datetime.now(UTC),
            prior_revision=None,
        )
        response = await runtime.async_get_settings_response(requested_at=datetime.now(UTC))
        assert "temp" not in response
        assert "mode_id" not in response
        assert response["setting"]["command"] == "push_live_data"
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_uncertain_auto_poll_returns_the_non_applying_companion() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        prior = runtime.auto_mode_revision
        _journal(
            runtime,
            {"auto_temp_low": 18.0},
            kind="auto",
            journaled_at=None,
            delivered_at=datetime.now(UTC),
        )
        response = await runtime.async_get_auto_mode_response(requested_at=datetime.now(UTC))
        assert response == {"last_update": prior, "auto_temp_low": {}, "auto_temp_high": {}}
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_timed_out_fan_command_is_observed_through_the_settings_echo() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime(timeout=0.05)
        assert runtime.settings_snapshot is not None
        old_fan = copy.deepcopy(runtime.settings_snapshot["fan"])
        desired_fan = {"mode": 1, "workingPerHour": 40}
        command = asyncio.create_task(runtime.async_request_settings_change({"fan": desired_fan}))
        await asyncio.sleep(0)
        delivered = await runtime.async_get_settings_response(requested_at=datetime.now(UTC))
        assert delivered["fan"] == desired_fan
        with pytest.raises(CommandOutcomeUncertainError):
            await command
        uncertain = runtime.uncertain_command
        assert uncertain is not None
        assert uncertain.delivered_at is not None

        # The echo applies nothing (pre-command revision) yet makes the firmware
        # upload its full settings, which is the only evidence for fan state.
        echo = await runtime.async_get_settings_response(requested_at=datetime.now(UTC))
        assert echo["fan"] == old_fan
        assert echo["setting"]["last_update"] == uncertain.prior_revision

        upload = settings_upload(SERIAL)
        upload["fan"] = desired_fan
        accept_settings_snapshot(
            runtime, upload, received_at=uncertain.delivered_at + timedelta(seconds=1)
        )
        assert runtime.uncertain_command is None
        await runtime.async_shutdown()

    asyncio.run(scenario())


# --- Monitor ordering and precision -------------------------------------------


def test_rejected_monitor_sample_is_not_monitor_freshness() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        before = runtime.last_monitor_upload
        sample_time = runtime.state.sample_time
        assert before is not None and sample_time is not None
        received_at = before + timedelta(seconds=5)
        await runtime.async_process_monitor_state(
            _full_monitor(sample_time - timedelta(seconds=5), received_at=received_at)
        )
        assert runtime.last_monitor_upload == before
        assert runtime.state.last_seen == received_at
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_same_second_full_monitor_is_accepted() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        sample_time = runtime.state.sample_time
        assert sample_time is not None
        received_at = sample_time + timedelta(seconds=1)
        await runtime.async_process_monitor_state(
            _full_monitor(sample_time, received_at=received_at, air_pressure=1000.0)
        )
        assert runtime.last_monitor_upload == received_at
        assert runtime.state.air_pressure == 1000.0
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_older_monitor_sample_cannot_revert_newer_uploaded_baselines() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        start = runtime.state.sample_time
        assert start is not None
        upload_at = start + timedelta(seconds=10)
        upload = settings_upload(SERIAL)
        upload["temp"] = 23.0
        accept_settings_snapshot(runtime, upload, received_at=upload_at)
        accept_auto_mode_snapshot(
            runtime,
            {"auto_temp_low": 18.0, "auto_temp_high": 23.0, "is_active": False, "mode": "heating"},
            received_at=upload_at,
        )

        # Sampled before the uploads, delivered after them.
        await runtime.async_process_monitor_state(
            _full_monitor(
                start + timedelta(seconds=5), received_at=upload_at + timedelta(seconds=1)
            )
        )
        assert runtime.settings_snapshot is not None
        assert runtime.auto_mode_snapshot is not None
        assert runtime.settings_snapshot["temp"] == 23.0
        assert runtime.auto_mode_snapshot["auto_temp_low"] == 18.0

        newer = upload_at + timedelta(seconds=2)
        await runtime.async_process_monitor_state(_full_monitor(newer))
        assert runtime.settings_snapshot["temp"] == 21.5
        assert runtime.auto_mode_snapshot["auto_temp_low"] == 19.0
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_auto_upload_newer_than_monitor_blocks_control() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        assert runtime.control_authority_block_reason is None
        assert runtime.last_monitor_upload is not None
        runtime.last_auto_mode_upload = runtime.last_monitor_upload + timedelta(seconds=1)
        assert runtime.control_authority_block_reason == "auto_newer_than_monitor"
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_float32_fahrenheit_monitor_value_does_not_rewrite_the_baseline() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        start = runtime.state.sample_time
        assert start is not None
        seventy_two_f = (72 - 32) * 5 / 9
        upload = settings_upload(SERIAL)
        upload["temp"] = seventy_two_f
        accept_settings_snapshot(runtime, upload, received_at=start + timedelta(seconds=1))
        revision = runtime.settings_revision

        await runtime.async_process_monitor_state(
            _full_monitor(start + timedelta(seconds=2), target_temperature=_float32(seventy_two_f))
        )
        assert runtime.settings_revision == revision
        assert runtime.settings_snapshot is not None
        assert runtime.settings_snapshot["temp"] == seventy_two_f
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_sparse_pressure_sentinel_clears_a_stale_value() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        start = runtime.state.sample_time
        assert start is not None
        await runtime.async_process_monitor_state(
            _full_monitor(start + timedelta(seconds=1), air_pressure=1013.0)
        )
        assert runtime.state.air_pressure == 1013.0

        sparse_at = start + timedelta(seconds=2)
        await runtime.async_process_monitor_state(
            NuveState(
                available=True, last_seen=sparse_at, sample_time=sparse_at, records_received=1
            )
        )
        assert runtime.state.air_pressure == 1013.0

        cleared_at = start + timedelta(seconds=3)
        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=cleared_at,
                sample_time=cleared_at,
                records_received=1,
                cleared_fields=frozenset({"air_pressure"}),
            )
        )
        assert runtime.state.air_pressure is None
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_device_clock_ahead_is_clamped_to_the_server_receipt_time() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        start = runtime.state.sample_time
        assert start is not None
        received_at = start + timedelta(seconds=1)
        await runtime.async_process_monitor_state(
            _full_monitor(
                received_at + timedelta(seconds=20),
                received_at=received_at,
                current_temperature=24.0,
            )
        )
        assert runtime.current_temperature_observed_at == received_at

        # A later server-clock observation is newer, even though the device
        # clock stamped the monitor sample further in the future.
        runtime.async_accept_current_sensors(
            {"current_temp": "22", "current_humidity": "55", "co2_id": 1},
            received_at=received_at + timedelta(seconds=5),
        )
        assert runtime.state.current_temperature == 22.0
        assert runtime.current_temperature_source == "current_sensors"
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_batched_pre_boundary_full_sync_cannot_borrow_a_later_record_time() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        start = runtime.state.sample_time
        assert start is not None
        delivered_at = start + timedelta(seconds=2)
        _journal(runtime, {"temp": 22.0}, journaled_at=None, delivered_at=delivered_at)

        post = delivered_at + timedelta(seconds=40)
        await runtime.async_process_monitor_states(
            [
                _full_monitor(start + timedelta(seconds=1), received_at=post),
                NuveState(
                    available=True,
                    last_seen=post,
                    sample_time=post,
                    current_temperature=21.0,
                    records_received=1,
                ),
            ]
        )
        assert runtime.uncertain_command is not None
        assert runtime.state.monitor_is_sync is False
        assert runtime.state.records_received >= 3

        await runtime.async_process_monitor_state(_full_monitor(post))
        assert runtime.uncertain_command is None
        await runtime.async_shutdown()

    asyncio.run(scenario())


# --- Coherent echoes and partial uploads -----------------------------------------


def test_coherent_settings_echo_does_not_display_an_unconfirmed_target() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime(timeout=5)
        command = asyncio.create_task(runtime.async_request_settings_change({"temp": 22.0}))
        await asyncio.sleep(0)
        requested_at = datetime.now(UTC)
        await runtime.async_get_settings_response(requested_at=requested_at)

        upload = settings_upload(SERIAL)
        upload["temp"] = 22.0
        accept_settings_snapshot(runtime, upload, received_at=requested_at + timedelta(seconds=1))
        assert runtime.state.target_temperature == 21.5
        assert runtime.authoritative_control_monitor_seen is True
        assert not command.done()
        command.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await command
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_coherent_auto_echo_does_not_display_unconfirmed_bounds() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime(timeout=5)
        command = asyncio.create_task(
            runtime.async_request_auto_mode_change({"auto_temp_low": 18.0})
        )
        await asyncio.sleep(0)
        requested_at = datetime.now(UTC)
        response = await runtime.async_get_auto_mode_response(requested_at=requested_at)
        assert response["auto_temp_low"] == 18.0

        accept_auto_mode_snapshot(
            runtime,
            {"auto_temp_low": 18.0, "auto_temp_high": 23.0, "is_active": False, "mode": "heating"},
            received_at=requested_at + timedelta(seconds=1),
        )
        assert runtime.state.auto_temperature_low == 19.0
        assert not command.done()
        command.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await command
        await runtime.async_shutdown()

    asyncio.run(scenario())


def _device_settings_body(runtime: NuveRuntime, **backlight: Any) -> dict[str, Any]:
    assert runtime.settings_snapshot is not None
    body = copy.deepcopy(runtime.settings_snapshot["settings"])
    body["sn"] = SERIAL
    body["backlight"] = {**runtime.settings_snapshot["backlight"], **backlight}
    return body


def _accept_device_settings(
    runtime: NuveRuntime, body: dict[str, Any], *, received_at: datetime
) -> str:
    revision, _, full = runtime.prepare_partial_settings("settings", body, received_at=received_at)
    return runtime.async_accept_partial_settings(
        full, prepared_revision=revision, received_at=received_at
    )


def test_device_settings_push_routes_its_backlight_sibling_and_revokes_authority() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        received_at = datetime.now(UTC) + timedelta(seconds=1)
        _accept_device_settings(
            runtime, _device_settings_body(runtime, on=False), received_at=received_at
        )
        snapshot = runtime.settings_snapshot
        assert snapshot is not None
        assert snapshot["backlight"]["on"] is False
        assert "backlight" not in snapshot["settings"]
        assert "sn" not in snapshot["settings"]
        assert runtime.authoritative_control_monitor_seen is False
        assert runtime.last_settings_upload == received_at
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_unchanged_device_settings_push_keeps_monitor_authority() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        before = runtime.last_settings_upload
        _accept_device_settings(
            runtime,
            _device_settings_body(runtime),
            received_at=datetime.now(UTC) + timedelta(seconds=1),
        )
        assert runtime.authoritative_control_monitor_seen is True
        assert runtime.last_settings_upload == before
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_local_edit_supersedes_a_conflicting_undelivered_command() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime(timeout=5)
        command = asyncio.create_task(
            runtime.async_request_settings_change({"backlight": {"on": False}})
        )
        await asyncio.sleep(0)
        _accept_device_settings(
            runtime,
            _device_settings_body(runtime, hue=0.5),
            received_at=datetime.now(UTC) + timedelta(seconds=1),
        )
        with pytest.raises(ControlStateChangedError):
            await asyncio.wait_for(command, timeout=1)
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_unrelated_local_edit_rebases_an_undelivered_command() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime(timeout=5)
        command = asyncio.create_task(
            runtime.async_request_settings_change({"fan": {"mode": 1, "workingPerHour": 40}})
        )
        await asyncio.sleep(0)
        body = _device_settings_body(runtime)
        body["brightness"] = 42
        _accept_device_settings(runtime, body, received_at=datetime.now(UTC) + timedelta(seconds=1))
        pending = runtime._pending_command
        assert pending is not None
        assert pending.payload["settings"]["brightness"] == 42
        command.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await command
        await runtime.async_shutdown()

    asyncio.run(scenario())
