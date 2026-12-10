"""Exact-boundary tests for the command lifecycle, poll delivery and monitor merge.

Each test drives the runtime through its listener-facing API with real uploads,
polls and monitor records, and pins one comparison or guard at the instant it
flips (equal timestamps, equal Auto bounds, half-present field families).
"""

from __future__ import annotations

import asyncio
import copy
from collections.abc import Coroutine
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

import custom_components.nuve_local.runtime.rules as runtime_rules
from custom_components.nuve_local.errors import (
    CommandOutcomeUncertainError,
    CommandTimeoutError,
    ControlNotReadyError,
    RuntimeStoppedError,
)
from custom_components.nuve_local.models import NuveMode, NuveState, NuveSystemType
from custom_components.nuve_local.runtime import NuveRuntime, UncertainCommand
from custom_components.nuve_local.runtime.records import PendingCommand
from tests.helpers import (
    accept_auto_mode_snapshot,
    accept_settings_snapshot,
    attach_memory_persistence,
    ready_runtime,
    settings_upload,
)

SERIAL = "00-000-000000"
MICROSECOND = timedelta(microseconds=1)
NEW_FAN = {"mode": 1, "workingPerHour": 40}


def _now() -> datetime:
    return datetime.now(UTC)


def _sparse(at: datetime, *, received_at: datetime | None = None, **fields: Any) -> NuveState:
    """Return a sparse monitor record sampled at ``at``."""

    return NuveState(
        available=True,
        last_seen=received_at or at,
        sample_time=at,
        records_received=1,
        **fields,
    )


def _full(at: datetime, **overrides: Any) -> NuveState:
    """Return a full monitor snapshot matching ``ready_runtime`` unless overridden."""

    values: dict[str, Any] = {
        "available": True,
        "last_seen": at,
        "sample_time": at,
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


def _settings_echo(runtime: NuveRuntime, **changes: Any) -> dict[str, Any]:
    upload = copy.deepcopy(runtime.settings_snapshot)
    assert upload is not None
    upload.update(changes)
    return upload


def _auto_upload(low: float, high: float) -> dict[str, Any]:
    return {"auto_temp_low": low, "auto_temp_high": high, "is_active": False, "mode": "heating"}


async def _queue(
    runtime: NuveRuntime, operation: Coroutine[Any, Any, None]
) -> tuple[asyncio.Task[None], PendingCommand]:
    command = asyncio.create_task(operation)
    await asyncio.sleep(0)
    pending = runtime._pending_command
    assert pending is not None and not pending.delivered
    return command, pending


async def _deliver(
    runtime: NuveRuntime,
    operation: Coroutine[Any, Any, None],
    *,
    delivered_at: datetime | None = None,
) -> tuple[asyncio.Task[None], PendingCommand]:
    """Queue a command and answer the device poll that carries it."""

    command, pending = await _queue(runtime, operation)
    requested_at = delivered_at or _now()
    if pending.kind == "settings":
        await runtime.async_get_settings_response(requested_at=requested_at)
    else:
        await runtime.async_get_auto_mode_response(requested_at=requested_at)
    # Without a response sender the runtime models an immediate response.
    assert pending.delivered and pending.delivered_at == requested_at
    return command, pending


async def _uncertain_after_timeout(
    runtime: NuveRuntime, operation: Coroutine[Any, Any, None], *, delivered_at: datetime
) -> UncertainCommand:
    command, _ = await _deliver(runtime, operation, delivered_at=delivered_at)
    with pytest.raises(CommandOutcomeUncertainError):
        await command
    uncertain = runtime.uncertain_command
    assert uncertain is not None and uncertain.delivered_at == delivered_at
    return uncertain


async def _settle() -> None:
    """Let a resolved command future reach its waiting task."""

    await asyncio.sleep(0.01)


async def _stop(runtime: NuveRuntime, command: asyncio.Task[None]) -> None:
    await runtime.async_shutdown()
    with pytest.raises(RuntimeStoppedError):
        await command


# --- Queueing (command_lifecycle) ---------------------------------------------


@pytest.mark.parametrize(
    ("changes", "queued"),
    [
        ({"auto_temp_low": 23.0}, False),
        ({"auto_temp_high": 19.0}, False),
        ({"auto_temp_low": 21.0, "auto_temp_high": 21.0}, False),
        ({"auto_temp_low": 22.0}, True),
    ],
)
def test_auto_range_with_equal_bounds_is_refused_before_queueing(
    changes: dict[str, float], queued: bool
) -> None:
    async def scenario() -> None:
        runtime = await ready_runtime(timeout=0.05)  # Auto 19.0 .. 23.0
        if queued:
            # Never fetched by a poll, so it times out rather than being refused.
            with pytest.raises(CommandTimeoutError):
                await runtime.async_request_auto_mode_change(changes)
        else:
            with pytest.raises(ControlNotReadyError):
                await runtime.async_request_auto_mode_change(changes)
        assert runtime._pending_command is None
        assert runtime.control_ready is True
        await runtime.async_shutdown()

    asyncio.run(scenario())


async def _settings_only_runtime() -> NuveRuntime:
    runtime = NuveRuntime(
        serial=SERIAL,
        control_enabled=True,
        paired=True,
        command_timeout_seconds=0.05,
        bootstrap_firmware_version="1.5.7.4",
        bootstrap_technician_url="https://contractor.invalid/preserved",
        bootstrap_metadata_confirmed=True,
        bootstrap_no_update_confirmed=True,
        temp_correction_version=1,
    )
    now = _now()
    accept_settings_snapshot(runtime, settings_upload(SERIAL), received_at=now)
    attach_memory_persistence(runtime)
    runtime.async_note_authenticated_contact(now)
    return runtime


@pytest.mark.parametrize("monitor_is_sync", [False, True])
def test_only_a_full_monitor_seeds_a_missing_auto_baseline(monitor_is_sync: bool) -> None:
    async def scenario() -> None:
        runtime = await _settings_only_runtime()
        assert runtime.has_settings_baseline and not runtime.has_auto_mode_baseline

        # A settings-only baseline answers Auto polls with nothing and refuses
        # Auto writes.
        assert await runtime.async_get_auto_mode_response(requested_at=_now()) == {}
        with pytest.raises(ControlNotReadyError):
            await runtime.async_request_auto_mode_change({"auto_temp_low": 20.0})
        assert runtime._pending_command is None

        await asyncio.sleep(0.002)
        await runtime.async_process_monitor_state(_full(_now(), monitor_is_sync=monitor_is_sync))
        # Live telemetry shows the bounds either way...
        assert runtime.state.auto_temperature_low == 19.0
        assert runtime.state.auto_temperature_high == 23.0
        # ...but only a full snapshot may seed the durable Auto baseline.
        assert runtime.has_auto_mode_baseline is monitor_is_sync
        if monitor_is_sync:
            assert runtime.auto_mode_snapshot == {"auto_temp_low": 19.0, "auto_temp_high": 23.0}
        else:
            assert runtime.auto_mode_snapshot is None
            assert runtime.control_block_reason == "auto_baseline_missing"
        await runtime.async_shutdown()

    asyncio.run(scenario())


# --- Settings-owned upload evidence (command_lifecycle) ------------------------


@pytest.mark.parametrize(("offset", "confirmed"), [(timedelta(0), False), (MICROSECOND, True)])
def test_fan_upload_received_at_the_delivery_instant_is_not_evidence(
    offset: timedelta, confirmed: bool
) -> None:
    async def scenario() -> None:
        runtime = await ready_runtime(timeout=5)
        command, pending = await _deliver(
            runtime, runtime.async_request_settings_change({"fan": NEW_FAN})
        )
        assert pending.delivered_at is not None
        accept_settings_snapshot(
            runtime,
            _settings_echo(runtime, fan=NEW_FAN),
            received_at=pending.delivered_at + offset,
        )
        await _settle()
        assert command.done() is confirmed
        if confirmed:
            await command
            assert runtime.uncertain_command is None
            assert runtime._pending_command is None
            await runtime.async_shutdown()
        else:
            assert runtime._pending_command is pending
            assert runtime.uncertain_command is not None
            await _stop(runtime, command)

    asyncio.run(scenario())


def test_unsent_settings_journal_ignores_a_fan_upload_past_its_horizon() -> None:
    """A journaled-but-unsent pending command owns the upload, not its journal.

    The poll is cancelled while its write-ahead journal is being written, so
    the command is journaled (delivered) but has no delivery boundary yet. Even
    an upload past the journal's horizon cannot confirm a body never sent.
    """

    async def scenario() -> None:
        runtime = await ready_runtime(timeout=5)
        gate = asyncio.Event()
        journal_started = asyncio.Event()

        async def listener(candidate: dict[str, Any]) -> None:
            if "uncertain_command" in candidate and not gate.is_set():
                journal_started.set()
                await gate.wait()

        runtime.async_set_persistence_listener(listener)
        command, pending = await _queue(
            runtime, runtime.async_request_settings_change({"fan": NEW_FAN})
        )
        poll = asyncio.create_task(runtime.async_get_settings_response(requested_at=_now()))
        await journal_started.wait()
        poll.cancel()
        await asyncio.sleep(0)
        gate.set()
        with pytest.raises(asyncio.CancelledError):
            await poll

        journal = runtime.uncertain_command
        assert pending.delivered and pending.delivered_at is None
        assert journal is not None and journal.journaled_at is not None
        horizon = journal.evidence_boundary()
        assert horizon is not None

        accept_settings_snapshot(
            runtime, _settings_echo(runtime, fan=NEW_FAN), received_at=horizon + MICROSECOND
        )
        await _settle()
        assert not command.done()
        assert runtime._pending_command is pending
        assert runtime.uncertain_command is not None
        await _stop(runtime, command)

    asyncio.run(scenario())


# --- Coherent echo and monitor ordering (command_lifecycle) --------------------


@pytest.mark.parametrize(("offset", "coherent"), [(timedelta(0), False), (MICROSECOND, True)])
def test_settings_echo_at_the_delivery_instant_is_not_a_coherent_echo(
    offset: timedelta, coherent: bool
) -> None:
    async def scenario() -> None:
        runtime = await ready_runtime(timeout=5)
        command, pending = await _deliver(
            runtime, runtime.async_request_settings_change({"temp": 22.0})
        )
        assert pending.delivered_at is not None
        received_at = pending.delivered_at + offset
        echo = _settings_echo(runtime, temp=22.0)
        accept_settings_snapshot(runtime, echo, received_at=received_at)
        assert runtime.authoritative_control_monitor_seen is coherent
        assert pending.coherent_echo_received_at == (received_at if coherent else None)

        # Echo first, then a matching monitor from the delivery second: it
        # confirms only when the echo provably followed delivery.
        await asyncio.sleep(0.002)
        await runtime.async_process_monitor_state(_sparse(_now(), target_temperature=22.0))
        await _settle()
        assert command.done() is coherent
        if coherent:
            await command
            assert runtime.settings_snapshot is not None
            assert runtime.settings_snapshot["temp"] == 22.0
            await runtime.async_shutdown()
        else:
            await _stop(runtime, command)

    asyncio.run(scenario())


@pytest.mark.parametrize(("offset", "remembered"), [(timedelta(0), False), (MICROSECOND, True)])
def test_matching_monitor_received_at_the_delivery_instant_is_not_remembered(
    offset: timedelta, remembered: bool
) -> None:
    async def scenario() -> None:
        runtime = await ready_runtime(timeout=5)
        command, pending = await _deliver(
            runtime, runtime.async_request_settings_change({"temp": 22.0})
        )
        delivered_at = pending.delivered_at
        assert delivered_at is not None
        await runtime.async_process_monitor_state(
            _sparse(delivered_at, received_at=delivered_at + offset, target_temperature=22.0)
        )
        assert (pending.matching_monitor_received_at is not None) is remembered
        assert not command.done()

        # Monitor first, then the coherent echo: it completes only a monitor
        # match that reached the server strictly after delivery.
        await asyncio.sleep(0.002)
        accept_settings_snapshot(runtime, _settings_echo(runtime, temp=22.0), received_at=_now())
        await _settle()
        assert command.done() is remembered
        if remembered:
            await command
            assert runtime.uncertain_command is None
            await runtime.async_shutdown()
        else:
            assert runtime.uncertain_command is not None
            await _stop(runtime, command)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("second_mode", "still_remembered"),
    [
        # Target present and matching, mode omitted: nothing contradicts.
        (None, True),
        # Target present and matching, mode present and contradicting.
        (NuveMode.HEAT, False),
    ],
)
def test_partial_monitor_forgets_a_remembered_match_only_on_contradiction(
    second_mode: NuveMode | None, still_remembered: bool
) -> None:
    async def scenario() -> None:
        runtime = await ready_runtime(timeout=5)  # HEAT at 21.5
        change = {"temp": 22.0, "mode_id": int(NuveMode.COOL)}
        command, pending = await _deliver(runtime, runtime.async_request_settings_change(change))

        await asyncio.sleep(0.002)
        await runtime.async_process_monitor_state(
            _sparse(_now(), target_temperature=22.0, mode=NuveMode.COOL)
        )
        assert pending.matching_monitor_received_at is not None

        await asyncio.sleep(0.002)
        await runtime.async_process_monitor_state(
            _sparse(_now(), target_temperature=22.0, mode=second_mode)
        )
        assert (pending.matching_monitor_received_at is not None) is still_remembered

        await asyncio.sleep(0.002)
        accept_settings_snapshot(runtime, _settings_echo(runtime, **change), received_at=_now())
        await _settle()
        assert command.done() is still_remembered
        if still_remembered:
            await command
            assert runtime.uncertain_command is None
            await runtime.async_shutdown()
        else:
            await _stop(runtime, command)

    asyncio.run(scenario())


# --- Uncertainty resolution from monitor (command_lifecycle) -------------------


def test_full_monitor_cannot_clear_the_journal_of_its_own_in_flight_command() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime(timeout=0.2)
        delivered_at = _now() - timedelta(seconds=40)
        command, pending = await _deliver(
            runtime,
            runtime.async_request_settings_change({"temp": 22.0}),
            delivered_at=delivered_at,
        )
        assert runtime.uncertain_command is not None

        # A complete, post-boundary full snapshot that does not show the new
        # setpoint: while the command itself is still awaiting confirmation,
        # it must not erase that command's durable uncertainty.
        await runtime.async_process_monitor_state(_full(_now()))
        assert runtime.uncertain_command is not None
        assert runtime._pending_command is pending
        assert not command.done()

        with pytest.raises(CommandOutcomeUncertainError):
            await command
        assert runtime.uncertain_command is not None
        assert runtime.control_block_reason == "command_outcome_uncertain"
        await runtime.async_shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("kind", "missing"),
    [
        ("settings", "mode"),
        ("settings", "target_temperature"),
        ("auto", "auto_temperature_high"),
        ("auto", "auto_temperature_low"),
    ],
)
def test_full_monitor_missing_half_of_a_field_family_keeps_the_uncertainty(
    kind: str, missing: str
) -> None:
    async def scenario() -> None:
        runtime = await ready_runtime(timeout=0.05)
        operation = (
            runtime.async_request_settings_change({"temp": 22.0})
            if kind == "settings"
            else runtime.async_request_auto_mode_change({"auto_temp_low": 20.0})
        )
        uncertain = await _uncertain_after_timeout(
            runtime, operation, delivered_at=_now() - timedelta(seconds=40)
        )

        await runtime.async_process_monitor_state(_full(_now(), **{missing: None}))
        assert runtime.uncertain_command == uncertain

        await asyncio.sleep(0.002)
        await runtime.async_process_monitor_state(_full(_now()))
        assert runtime.uncertain_command is None
        await runtime.async_shutdown()

    asyncio.run(scenario())


# --- Poll delivery (polling) ------------------------------------------------------


def test_uncertain_temperature_and_mode_command_cycles_the_monitor_resync() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime(timeout=0.05)
        change = {"temp": 22.0, "mode_id": int(NuveMode.COOL)}
        uncertain = await _uncertain_after_timeout(
            runtime,
            runtime.async_request_settings_change(change),
            delivered_at=_now() - timedelta(seconds=40),
        )
        assert set(uncertain.desired) == {"temp", "mode_id"}

        # Both fields are monitor-owned: past the boundary the poll cycles the
        # non-applying reset rather than repeating the uncertain echo.
        reset = await runtime.async_get_settings_response(requested_at=_now())
        assert "temp" not in reset
        assert "command" not in reset["setting"]

        await runtime.async_process_monitor_state(
            _full(_now(), target_temperature=22.0, mode=NuveMode.COOL)
        )
        assert runtime.uncertain_command is None
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_schedule_preserving_wake_uses_the_live_data_command_time() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        # An unchanged later upload advances the Settings revision but keeps
        # the live-data command time the device has already run.
        await asyncio.sleep(0.002)
        accept_settings_snapshot(runtime, _settings_echo(runtime), received_at=_now())
        command_time = runtime.live_data_command_time
        assert command_time is not None and command_time != runtime.settings_revision

        await asyncio.sleep(0.002)
        await runtime.async_process_monitor_state(_full(_now(), schedule_type=0))
        assert runtime.schedule_authority_block_reason == "schedule_active"

        wake = await runtime.async_get_settings_response(requested_at=_now())
        assert "temp" not in wake
        assert wake["setting"]["last_update"] == runtime.settings_revision
        assert wake["setting"]["command"] == "push_live_data"
        assert wake["setting"]["command_time"] == command_time

        # Without a recorded command time the wake falls back to the revision.
        runtime.live_data_command_time = None
        wake = await runtime.async_get_settings_response(requested_at=_now())
        assert wake["setting"]["command_time"] == runtime.settings_revision
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_delivery_boundary_keeps_the_write_ahead_journal_record() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime(timeout=0.05)
        saved = attach_memory_persistence(runtime)
        prior = runtime.settings_revision
        assert prior is not None
        uncertain = await _uncertain_after_timeout(
            runtime, runtime.async_request_settings_change({"temp": 22.0}), delivered_at=_now()
        )
        # The boundary was added to the write-ahead record, not a fresh one.
        assert uncertain.prior_revision == prior
        assert uncertain.journaled_at is not None
        assert saved[-1]["uncertain_command"]["prior_revision"] == prior
        assert saved[-1]["uncertain_command"]["journaled_at"] == uncertain.journaled_at.isoformat()

        # So, inside the skew window, the Settings poll is the non-reverting
        # echo at the pre-command revision rather than the stateless wake.
        echo = await runtime.async_get_settings_response(requested_at=_now())
        assert echo["setting"]["last_update"] == prior
        assert echo["temp"] == 21.5
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_gate_closing_during_the_journal_write_withdraws_the_unsent_command() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime(timeout=5)
        saved: list[dict[str, Any]] = []

        async def listener(candidate: dict[str, Any]) -> None:
            saved.append(copy.deepcopy(candidate))
            if len(saved) == 1:
                # The liveness timer fires while the journal write is awaited.
                runtime._async_mark_unavailable()

        runtime.async_set_persistence_listener(listener)
        command, _ = await _queue(runtime, runtime.async_request_settings_change({"temp": 22.0}))
        sent: list[dict[str, Any]] = []

        async def sender(body: dict[str, Any]) -> None:
            sent.append(body)

        response = await runtime.async_get_settings_response(
            requested_at=_now(), response_sender=sender
        )
        assert response == {}
        assert sent == []
        with pytest.raises(ControlNotReadyError):
            await command
        assert "uncertain_command" in saved[0]
        assert "uncertain_command" not in saved[-1]
        assert runtime.uncertain_command is None
        assert runtime._pending_command is None
        await runtime.async_shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("gate", ["liveness", "schedule"])
def test_gate_closing_during_the_send_resolves_the_caller_immediately(gate: str) -> None:
    async def scenario() -> None:
        runtime = await ready_runtime(timeout=30)
        command, _ = await _queue(runtime, runtime.async_request_settings_change({"temp": 22.0}))

        async def sender(body: dict[str, Any]) -> None:
            if gate == "liveness":
                runtime._async_mark_unavailable()
            else:
                runtime.async_update_state(replace(runtime.state, schedule_type=0))

        response = await runtime.async_get_settings_response(
            requested_at=_now(), response_sender=sender
        )
        assert response["temp"] == 22.0
        if gate == "liveness":
            assert runtime.can_enable_control is False
            assert runtime.schedule_authority_block_reason is None
        else:
            assert runtime.can_enable_control is True
            assert runtime.schedule_authority_block_reason == "schedule_active"
        # Resolved now, not after the 30 s command timeout.
        with pytest.raises(CommandOutcomeUncertainError):
            await asyncio.wait_for(command, timeout=1)
        assert runtime.uncertain_command is not None
        await runtime.async_shutdown()

    asyncio.run(scenario())


# --- Monitor merge ordering (monitor) ---------------------------------------------


@pytest.mark.parametrize("family", ["settings", "auto"])
@pytest.mark.parametrize(("offset", "adopted"), [(timedelta(0), False), (MICROSECOND, True)])
def test_monitor_sample_at_the_upload_instant_cannot_rewrite_the_uploaded_baseline(
    family: str, offset: timedelta, adopted: bool
) -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        await asyncio.sleep(0.002)
        uploaded_at = _now()
        if family == "settings":
            accept_settings_snapshot(
                runtime, _settings_echo(runtime, temp=22.0), received_at=uploaded_at
            )
            record = _sparse(uploaded_at + offset, target_temperature=23.0)
        else:
            accept_auto_mode_snapshot(runtime, _auto_upload(20.0, 23.0), received_at=uploaded_at)
            record = _sparse(uploaded_at + offset, auto_temperature_low=21.0)

        await runtime.async_process_monitor_state(record)
        if family == "settings":
            assert runtime.state.target_temperature == 23.0
            assert runtime.settings_snapshot is not None
            assert runtime.settings_snapshot["temp"] == (23.0 if adopted else 22.0)
        else:
            assert runtime.state.auto_temperature_low == 21.0
            assert runtime.auto_mode_snapshot is not None
            assert runtime.auto_mode_snapshot["auto_temp_low"] == (21.0 if adopted else 20.0)
        await runtime.async_shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize(("offset", "monitor_wins"), [(timedelta(0), False), (MICROSECOND, True)])
def test_monitor_room_temperature_at_the_sensor_instant_keeps_the_sensor_value(
    offset: timedelta, monitor_wins: bool
) -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        await asyncio.sleep(0.002)
        sensed_at = _now()
        runtime.async_accept_current_sensors(
            {"current_temp": "20.0", "current_humidity": "41.0", "co2_id": 1},
            received_at=sensed_at,
        )
        await runtime.async_process_monitor_state(
            _sparse(sensed_at + offset, current_temperature=25.0)
        )
        assert runtime.state.current_temperature == (25.0 if monitor_wins else 20.0)
        assert runtime.current_temperature_source == (
            "monitor" if monitor_wins else "current_sensors"
        )
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_rejected_monitor_sample_never_downgrades_liveness() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        last_monitor_upload = runtime.last_monitor_upload
        await asyncio.sleep(0.002)
        seen_at = _now()
        await runtime.async_process_monitor_state(
            NuveState(available=False, last_seen=seen_at, sample_time=None, records_received=1)
        )
        assert runtime.state.available is True
        assert runtime.state.last_seen == seen_at
        assert runtime.last_monitor_upload == last_monitor_upload
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_rejected_monitor_sample_still_proves_liveness() -> None:
    async def scenario() -> None:
        runtime = NuveRuntime(serial=SERIAL, paired=True)
        attach_memory_persistence(runtime)
        assert runtime.state.available is False
        seen_at = _now()
        await runtime.async_process_monitor_state(
            NuveState(available=True, last_seen=seen_at, sample_time=None)
        )
        assert runtime.state.available is True
        assert runtime.state.last_seen == seen_at
        assert runtime.last_monitor_upload is None
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_accepted_monitor_takes_its_last_seen_and_keeps_the_previous_one_when_absent() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        previous = runtime.state.last_seen
        assert previous is not None

        await asyncio.sleep(0.002)
        sampled_at = _now()
        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=None,
                sample_time=sampled_at,
                current_temperature=21.0,
                records_received=1,
            )
        )
        assert runtime.state.sample_time == sampled_at
        assert runtime.state.current_temperature == 21.0
        assert runtime.state.last_seen == previous

        await asyncio.sleep(0.002)
        later = _now()
        await runtime.async_process_monitor_state(_sparse(later))
        assert runtime.state.last_seen == later
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_device_mode_change_rebases_an_undelivered_settings_command() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime(timeout=5)  # HEAT at 21.5
        command, pending = await _queue(
            runtime, runtime.async_request_settings_change({"temp": 22.0})
        )
        await asyncio.sleep(0.002)
        await runtime.async_process_monitor_state(_sparse(_now(), mode=NuveMode.COOL))
        assert runtime.settings_snapshot is not None
        assert runtime.settings_snapshot["mode_id"] == int(NuveMode.COOL)
        assert not command.done()

        # The queued body carries the device's own mode change, not a revert.
        response = await runtime.async_get_settings_response(requested_at=_now())
        assert pending.delivered
        assert response["temp"] == 22.0
        assert response["mode_id"] == int(NuveMode.COOL)
        await _stop(runtime, command)

    asyncio.run(scenario())


def test_device_bound_change_rebases_an_undelivered_auto_command() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime(timeout=5)  # Auto 19.0 .. 23.0
        command, pending = await _queue(
            runtime, runtime.async_request_auto_mode_change({"auto_temp_low": 20.0})
        )
        await asyncio.sleep(0.002)
        await runtime.async_process_monitor_state(_sparse(_now(), auto_temperature_high=24.0))
        assert runtime.auto_mode_snapshot == {"auto_temp_low": 19.0, "auto_temp_high": 24.0}
        assert not command.done()

        response = await runtime.async_get_auto_mode_response(requested_at=_now())
        assert pending.delivered
        assert response["auto_temp_low"] == 20.0
        assert response["auto_temp_high"] == 24.0
        await _stop(runtime, command)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("kind", "change", "unrelated", "confirming"),
    [
        ("settings", {"temp": 22.0}, {"mode": NuveMode.HEAT}, {"target_temperature": 22.0}),
        (
            "settings",
            {"mode_id": int(NuveMode.COOL)},
            {"target_temperature": 21.5},
            {"mode": NuveMode.COOL},
        ),
        (
            "auto",
            {"auto_temp_low": 20.0},
            {"auto_temperature_high": 23.0},
            {"auto_temperature_low": 20.0},
        ),
        (
            "auto",
            {"auto_temp_high": 24.0},
            {"auto_temperature_low": 19.0},
            {"auto_temperature_high": 24.0},
        ),
    ],
)
def test_post_queue_monitor_without_the_queued_field_leaves_the_command_queued(
    kind: str,
    change: dict[str, Any],
    unrelated: dict[str, Any],
    confirming: dict[str, Any],
) -> None:
    async def scenario() -> None:
        runtime = await ready_runtime(timeout=5)
        operation = (
            runtime.async_request_settings_change(change)
            if kind == "settings"
            else runtime.async_request_auto_mode_change(change)
        )
        command, pending = await _queue(runtime, operation)
        # Make "now" clearly newer than the queue boundary at the real skew.
        pending.queued_at = _now() - timedelta(
            seconds=runtime_rules.MONITOR_FUTURE_SKEW_SECONDS + 1
        )

        # Post-queue evidence that omits the queued field says nothing about it.
        await runtime.async_process_monitor_state(_sparse(_now(), **unrelated))
        await _settle()
        assert not command.done()
        assert runtime._pending_command is pending and not pending.delivered

        # The same evidence carrying the queued value resolves it.
        await asyncio.sleep(0.002)
        await runtime.async_process_monitor_state(_sparse(_now(), **confirming))
        await asyncio.wait_for(command, timeout=1)
        assert runtime._pending_command is None
        await runtime.async_shutdown()

    asyncio.run(scenario())
