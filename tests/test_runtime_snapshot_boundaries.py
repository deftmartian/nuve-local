"""Exact-boundary tests for snapshot acceptance, baseline restore and bootstrap expiry."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, Literal

import pytest

import custom_components.nuve_local.runtime.bootstrap as bootstrap_module
from custom_components.nuve_local.const import BOOTSTRAP_WINDOW_SECONDS
from custom_components.nuve_local.errors import ControlNotReadyError
from custom_components.nuve_local.models import NuveMode, NuveState
from custom_components.nuve_local.runtime import NuveRuntime, PendingCommand
from custom_components.nuve_local.runtime.rules import command_payload
from tests.helpers import (
    accept_auto_mode_snapshot,
    accept_partial_settings,
    accept_settings_snapshot,
    attach_memory_persistence,
    ready_runtime,
    settings_upload,
)

SERIAL = "00-000-000000"
EPSILON = timedelta(microseconds=1)
REVISION = "2026-08-09 06:00:00"
Kind = Literal["settings", "auto"]


def _auto_upload(low: float = 19.0, high: float = 23.0) -> dict[str, Any]:
    return {"auto_temp_low": low, "auto_temp_high": high, "is_active": False, "mode": "heating"}


def _queue(runtime: NuveRuntime, kind: Kind, desired: dict[str, Any]) -> PendingCommand:
    baseline = runtime.settings_snapshot if kind == "settings" else runtime.auto_mode_snapshot
    assert baseline is not None
    return runtime._queue_command_locked(kind, desired, command_payload(baseline, desired))


def _deliver(
    runtime: NuveRuntime, kind: Kind, desired: dict[str, Any], *, delivered_at: datetime
) -> PendingCommand:
    pending = _queue(runtime, kind, desired)
    pending.delivered = True
    pending.delivered_at = delivered_at
    return pending


def _last_upload_echo(runtime: NuveRuntime, family: str) -> str:
    results = [
        item["result"]
        for item in runtime.sanitized_event_trace
        if item["event"] == "upload_echo" and item["family"] == family
    ]
    assert results
    return results[-1]


# --- Undelivered pending command withdrawal (snapshots L102 / L226) ----------


def test_settings_upload_withdraws_an_undelivered_settings_command() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        pending = _queue(runtime, "settings", {"temp": 22.0})
        accept_settings_snapshot(
            runtime, settings_upload(SERIAL), received_at=datetime.now(UTC) + timedelta(seconds=1)
        )
        assert runtime._pending_command is None
        assert pending.future.result() == "state_changed"
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_settings_upload_keeps_an_undelivered_auto_command() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        pending = _queue(runtime, "auto", {"auto_temp_low": 18.0})
        accept_settings_snapshot(
            runtime, settings_upload(SERIAL), received_at=datetime.now(UTC) + timedelta(seconds=1)
        )
        assert runtime._pending_command is pending
        assert not pending.future.done()
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_settings_upload_keeps_a_delivered_settings_command_without_echo() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        delivered_at = datetime.now(UTC)
        pending = _deliver(runtime, "settings", {"temp": 22.0}, delivered_at=delivered_at)
        # The upload still carries the old 21.5 target: neither an echo nor a
        # resolution, so the delivered command keeps waiting for evidence.
        accept_settings_snapshot(
            runtime, settings_upload(SERIAL), received_at=delivered_at + timedelta(seconds=1)
        )
        assert runtime._pending_command is pending
        assert not pending.future.done()
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_auto_upload_withdraws_an_undelivered_auto_command() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        pending = _queue(runtime, "auto", {"auto_temp_low": 18.0})
        accept_auto_mode_snapshot(
            runtime, _auto_upload(), received_at=datetime.now(UTC) + timedelta(seconds=1)
        )
        assert runtime._pending_command is None
        assert pending.future.result() == "state_changed"
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_auto_upload_keeps_an_undelivered_settings_command() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        pending = _queue(runtime, "settings", {"temp": 22.0})
        accept_auto_mode_snapshot(
            runtime, _auto_upload(), received_at=datetime.now(UTC) + timedelta(seconds=1)
        )
        assert runtime._pending_command is pending
        assert not pending.future.done()
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_auto_upload_keeps_a_delivered_auto_command_without_echo() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        delivered_at = datetime.now(UTC)
        pending = _deliver(runtime, "auto", {"auto_temp_low": 18.0}, delivered_at=delivered_at)
        accept_auto_mode_snapshot(
            runtime, _auto_upload(), received_at=delivered_at + timedelta(seconds=1)
        )
        assert runtime._pending_command is pending
        assert not pending.future.done()
        await runtime.async_shutdown()

    asyncio.run(scenario())


# --- upload_echo classification (snapshots L134 / L240) ----------------------


def test_settings_upload_echo_classification() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        at = datetime.now(UTC) + timedelta(seconds=1)

        # Canonical echo with no permitted changes is "canonical", not expected.
        accept_settings_snapshot(runtime, settings_upload(SERIAL), received_at=at)
        assert _last_upload_echo(runtime, "settings") == "canonical"

        delivered_at = at + timedelta(seconds=1)
        _deliver(runtime, "settings", {"temp": 22.0}, delivered_at=delivered_at)
        # Carries the queued temp, but also a local hold edit: not canonical.
        changed = settings_upload(SERIAL)
        changed["temp"] = 22.0
        changed["hold"] = True
        accept_settings_snapshot(runtime, changed, received_at=delivered_at + timedelta(seconds=1))
        assert _last_upload_echo(runtime, "settings") == "changed"
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_settings_upload_echo_of_delivered_command_is_expected() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        delivered_at = datetime.now(UTC) + timedelta(seconds=1)
        _deliver(runtime, "settings", {"temp": 22.0}, delivered_at=delivered_at)
        echo = settings_upload(SERIAL)
        echo["temp"] = 22.0
        accept_settings_snapshot(runtime, echo, received_at=delivered_at + timedelta(seconds=1))
        assert _last_upload_echo(runtime, "settings") == "expected_command"
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_auto_upload_echo_classification() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        at = datetime.now(UTC) + timedelta(seconds=1)

        accept_auto_mode_snapshot(runtime, _auto_upload(), received_at=at)
        assert _last_upload_echo(runtime, "auto") == "canonical"

        delivered_at = at + timedelta(seconds=1)
        _deliver(runtime, "auto", {"auto_temp_low": 18.0}, delivered_at=delivered_at)
        # The queued low bound plus an unrequested high-bound change.
        accept_auto_mode_snapshot(
            runtime, _auto_upload(18.0, 24.0), received_at=delivered_at + timedelta(seconds=1)
        )
        assert _last_upload_echo(runtime, "auto") == "changed"
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_auto_upload_echo_of_delivered_command_is_expected() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        delivered_at = datetime.now(UTC) + timedelta(seconds=1)
        _deliver(runtime, "auto", {"auto_temp_low": 18.0}, delivered_at=delivered_at)
        accept_auto_mode_snapshot(
            runtime, _auto_upload(18.0, 23.0), received_at=delivered_at + timedelta(seconds=1)
        )
        assert _last_upload_echo(runtime, "auto") == "expected_command"
        await runtime.async_shutdown()

    asyncio.run(scenario())


# --- Partial echo exactly at the delivery instant (snapshots L440) -----------


@pytest.mark.parametrize(
    ("after_delivery", "expected_result", "authority_kept"),
    [
        (timedelta(0), "changed", False),
        (EPSILON, "expected_command", True),
    ],
)
def test_partial_echo_must_strictly_follow_delivery(
    after_delivery: timedelta, expected_result: str, authority_kept: bool
) -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        assert runtime.authoritative_control_monitor_seen is True
        baseline = runtime.settings_section("settings")
        assert baseline is not None
        delivered_at = datetime.now(UTC) + timedelta(seconds=1)
        _deliver(
            runtime,
            "settings",
            {"settings": {**baseline, "brightness": 50}},
            delivered_at=delivered_at,
        )
        accept_partial_settings(
            runtime, "settings", {"brightness": 50}, received_at=delivered_at + after_delivery
        )
        assert _last_upload_echo(runtime, "settings") == expected_result
        assert runtime.authoritative_control_monitor_seen is authority_kept
        await runtime.async_shutdown()

    asyncio.run(scenario())


# --- Room temperature ordering (snapshots L454 / L567-L569) ------------------


def _sensors(temp: str, humidity: str = "50") -> dict[str, Any]:
    return {"current_temp": temp, "current_humidity": humidity, "co2_id": 1}


def test_current_sensors_accept_equal_and_reject_strictly_older_observations() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        at = datetime.now(UTC) + timedelta(seconds=5)

        runtime.current_temperature_observed_at = None
        runtime.async_accept_current_sensors(_sensors("22.0"), received_at=at)
        assert runtime.state.current_temperature == 22.0
        assert runtime.current_temperature_observed_at == at

        # The same instant is not older: the later arrival wins.
        runtime.async_accept_current_sensors(_sensors("23.0"), received_at=at)
        assert runtime.state.current_temperature == 23.0

        # One microsecond older keeps the temperature but still merges humidity.
        runtime.async_accept_current_sensors(_sensors("24.0", "60"), received_at=at - EPSILON)
        assert runtime.state.current_temperature == 23.0
        assert runtime.state.current_humidity == 60.0
        assert runtime.current_temperature_observed_at == at
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_settings_upload_room_temperature_uses_inclusive_observation_order() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        at = datetime.now(UTC) + timedelta(seconds=5)
        runtime.async_accept_current_sensors(_sensors("25.0"), received_at=at)
        assert runtime.current_temperature_source == "current_sensors"

        same_instant = settings_upload(SERIAL)
        same_instant["current_temp"] = "19.5"
        accept_settings_snapshot(runtime, same_instant, received_at=at)
        assert runtime.state.current_temperature == 19.5
        assert runtime.current_temperature_source == "settings"
        assert runtime.current_temperature_observed_at == at

        stale = settings_upload(SERIAL)
        stale["current_temp"] = "18.0"
        accept_settings_snapshot(runtime, stale, received_at=at - EPSILON)
        assert runtime.state.current_temperature == 19.5
        assert runtime.current_temperature_observed_at == at
        await runtime.async_shutdown()

    asyncio.run(scenario())


# --- Restore: persistence flags (snapshots L486) -----------------------------


@pytest.mark.parametrize(
    ("data", "latched", "recovered", "resync"),
    [
        ({}, False, False, False),
        ({"persistence_fault": True}, True, False, False),
        ({"recovered_from_previous": True}, True, True, True),
    ],
)
def test_restore_latches_on_either_persistence_flag_alone(
    data: dict[str, Any], latched: bool, recovered: bool, resync: bool
) -> None:
    runtime = NuveRuntime(serial=SERIAL, paired=True)
    runtime.async_restore_persistent_baselines(data)
    assert runtime.persistence_fault_latched is latched
    assert runtime.persistence_healthy is not latched
    assert runtime.persistence_recovered_from_previous is recovered
    assert runtime.recovery_resync_required is resync


# --- Restore: a baseline needs both body and revision (snapshots L503/L515) --


def test_restore_ignores_settings_without_revision_and_revision_without_settings() -> None:
    body_only = NuveRuntime(serial=SERIAL, paired=True)
    body_only.async_restore_persistent_baselines({"settings": settings_upload(SERIAL)})
    assert body_only.settings_snapshot is None
    assert body_only.live_data_command_time is None
    assert body_only.state.target_temperature is None
    assert body_only.state.mode is None

    revision_only = NuveRuntime(serial=SERIAL, paired=True)
    revision_only.async_restore_persistent_baselines({"settings_revision": REVISION})
    assert revision_only.settings_revision is None
    assert revision_only.state.settings_revision is None

    both = NuveRuntime(serial=SERIAL, paired=True)
    upload = settings_upload(SERIAL)
    upload["current_temp"] = "30.0"
    both.async_restore_persistent_baselines({"settings": upload, "settings_revision": REVISION})
    assert both.has_settings_baseline
    assert both.live_data_command_time == REVISION
    assert both.state.target_temperature == 21.5
    assert both.state.mode is NuveMode.HEAT
    # A persisted room reading is historical and never restored as live state.
    assert both.state.current_temperature is None
    assert both.current_temperature_observed_at is None


def test_restore_ignores_auto_without_revision_and_revision_without_auto() -> None:
    body_only = NuveRuntime(serial=SERIAL, paired=True)
    body_only.async_restore_persistent_baselines(
        {"auto_mode": {"auto_temp_low": 19.0, "auto_temp_high": 23.0}}
    )
    assert body_only.auto_mode_snapshot is None
    assert body_only.state.auto_temperature_low is None
    assert body_only.state.auto_temperature_high is None

    revision_only = NuveRuntime(serial=SERIAL, paired=True)
    revision_only.async_restore_persistent_baselines({"auto_mode_revision": REVISION})
    assert revision_only.auto_mode_revision is None

    both = NuveRuntime(serial=SERIAL, paired=True)
    both.async_restore_persistent_baselines(
        {
            "auto_mode": {"auto_temp_low": 19.0, "auto_temp_high": 23.0},
            "auto_mode_revision": REVISION,
        }
    )
    assert both.has_auto_mode_baseline
    assert both.state.auto_temperature_low == 19.0
    assert both.state.auto_temperature_high == 23.0


# --- Restore: uncertain-command journal validation (snapshots L542-L548) -----

_DELIVERED = datetime(2026, 8, 9, 6, 0, tzinfo=UTC)
_VALID_UNCERTAIN: dict[str, Any] = {
    "kind": "settings",
    "desired": {"temp": 22.0},
    "delivered_at": None,
    "revision": None,
    "journaled_at": None,
    "prior_revision": None,
}


@pytest.mark.parametrize(
    "overrides",
    [
        {},
        {"kind": "auto", "desired": {"auto_temp_low": 18.0}},
        {"delivered_at": _DELIVERED, "journaled_at": _DELIVERED, "prior_revision": REVISION},
    ],
)
def test_restore_accepts_well_formed_uncertain_journal(overrides: dict[str, Any]) -> None:
    journal = {**_VALID_UNCERTAIN, **overrides}
    runtime = NuveRuntime(serial=SERIAL, paired=True)
    runtime.async_restore_persistent_baselines({"uncertain_command": journal})
    uncertain = runtime.uncertain_command
    assert uncertain is not None
    assert uncertain.kind == journal["kind"]
    assert uncertain.desired == journal["desired"]
    assert uncertain.delivered_at == journal["delivered_at"]
    assert uncertain.journaled_at == journal["journaled_at"]
    assert uncertain.prior_revision == journal["prior_revision"]


@pytest.mark.parametrize(
    "overrides",
    [
        {"kind": "monitor"},
        {"desired": [("temp", 22.0)]},
        {"delivered_at": _DELIVERED.isoformat()},
        {"journaled_at": _DELIVERED.isoformat()},
        {"prior_revision": 20260809},
    ],
)
def test_restore_drops_malformed_uncertain_journal(overrides: dict[str, Any]) -> None:
    runtime = NuveRuntime(serial=SERIAL, paired=True)
    runtime.async_restore_persistent_baselines(
        {"uncertain_command": {**_VALID_UNCERTAIN, **overrides}}
    )
    assert runtime.uncertain_command is None


# --- Merge guards: active schedule and preserved command fields --------------


@pytest.mark.parametrize(
    ("schedule_type", "current_target", "expected_target"),
    [
        (0, 18.0, 18.0),
        (8, 18.0, 18.0),
        (0, None, 21.5),
        (9, 18.0, 21.5),
        (None, 18.0, 21.5),
    ],
)
def test_settings_upload_keeps_monitor_target_only_under_an_active_schedule(
    schedule_type: int | None, current_target: float | None, expected_target: float
) -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        runtime.state = replace(
            runtime.state, schedule_type=schedule_type, target_temperature=current_target
        )
        accept_settings_snapshot(
            runtime, settings_upload(SERIAL), received_at=datetime.now(UTC) + timedelta(seconds=1)
        )
        assert runtime.state.target_temperature == expected_target
        await runtime.async_shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("deliver", "cleared", "expected_target", "expected_mode"),
    [
        # A coherent echo keeps the monitor-owned values until telemetry confirms.
        (True, None, 21.5, NuveMode.HEAT),
        # With nothing live to preserve, the echoed value is the only state.
        (True, "target_temperature", 22.0, NuveMode.HEAT),
        (True, "mode", 21.5, NuveMode.COOL),
        # A non-echo upload is adopted outright.
        (False, None, 22.0, NuveMode.COOL),
    ],
)
def test_settings_echo_preserves_only_present_live_command_fields(
    deliver: bool, cleared: str | None, expected_target: float, expected_mode: NuveMode
) -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        assert runtime.state.target_temperature == 21.5
        assert runtime.state.mode is NuveMode.HEAT
        delivered_at = datetime.now(UTC) + timedelta(seconds=1)
        if deliver:
            _deliver(
                runtime,
                "settings",
                {"temp": 22.0, "mode_id": int(NuveMode.COOL)},
                delivered_at=delivered_at,
            )
        if cleared is not None:
            runtime.state = replace(runtime.state, **{cleared: None})
        echo = settings_upload(SERIAL)
        echo["temp"] = 22.0
        echo["mode_id"] = int(NuveMode.COOL)
        accept_settings_snapshot(runtime, echo, received_at=delivered_at + timedelta(seconds=1))
        assert runtime.state.target_temperature == expected_target
        assert runtime.state.mode is expected_mode
        await runtime.async_shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("deliver", "cleared", "expected_low", "expected_high"),
    [
        (True, None, 19.0, 23.0),
        (True, "auto_temperature_low", 18.0, 23.0),
        (True, "auto_temperature_high", 19.0, 24.0),
        (False, None, 18.0, 24.0),
    ],
)
def test_auto_echo_preserves_only_present_live_bounds(
    deliver: bool, cleared: str | None, expected_low: float, expected_high: float
) -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        delivered_at = datetime.now(UTC) + timedelta(seconds=1)
        if deliver:
            _deliver(
                runtime,
                "auto",
                {"auto_temp_low": 18.0, "auto_temp_high": 24.0},
                delivered_at=delivered_at,
            )
        if cleared is not None:
            runtime.state = replace(runtime.state, **{cleared: None})
        accept_auto_mode_snapshot(
            runtime, _auto_upload(18.0, 24.0), received_at=delivered_at + timedelta(seconds=1)
        )
        assert runtime.state.auto_temperature_low == expected_low
        assert runtime.state.auto_temperature_high == expected_high
        await runtime.async_shutdown()

    asyncio.run(scenario())


# --- Bootstrap gates and expiry boundaries -----------------------------------


def _bootstrap_runtime(**overrides: Any) -> NuveRuntime:
    values: dict[str, Any] = {
        "serial": SERIAL,
        "paired": True,
        "state": NuveState(available=True),
        "bootstrap_firmware_version": "1.5.7.4",
        "bootstrap_technician_url": "https://contractor.invalid/preserved",
        "bootstrap_metadata_confirmed": True,
        "bootstrap_no_update_confirmed": True,
    }
    values.update(overrides)
    return NuveRuntime(**values)


def _make_monitor_fresh(runtime: NuveRuntime) -> datetime:
    now = datetime.now(UTC)
    runtime.last_monitor_upload = now
    runtime.state = NuveState(available=True, last_seen=now, sample_time=now, records_received=1)
    return now


async def _armed_bootstrap() -> tuple[NuveRuntime, list[dict[str, Any]], datetime]:
    runtime = _bootstrap_runtime()
    saved = attach_memory_persistence(runtime)
    now = _make_monitor_fresh(runtime)
    await runtime.async_arm_baseline_bootstrap(armed_at=now)
    expires_at = runtime.bootstrap_armed_until
    assert expires_at == now + timedelta(seconds=BOOTSTRAP_WINDOW_SECONDS)
    assert runtime.bootstrap_status == "armed"
    return runtime, saved, expires_at


def _freeze_bootstrap_clock(monkeypatch: pytest.MonkeyPatch, instant: datetime) -> None:
    monkeypatch.setattr(bootstrap_module, "datetime", SimpleNamespace(now=lambda tz=None: instant))


def test_arming_requires_serve_safety_when_every_other_gate_is_open() -> None:
    async def scenario() -> None:
        runtime = _bootstrap_runtime(bootstrap_no_update_confirmed=False)
        saved = attach_memory_persistence(runtime)
        now = _make_monitor_fresh(runtime)
        assert runtime.monitor_is_fresh
        assert runtime.can_serve_bootstrap is False
        assert runtime.can_arm_bootstrap is False
        with pytest.raises(ControlNotReadyError):
            await runtime.async_arm_baseline_bootstrap(armed_at=now)
        assert runtime.bootstrap_status == "idle"
        assert saved == []

        runtime.bootstrap_no_update_confirmed = True
        assert runtime.can_arm_bootstrap is True
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_bootstrap_is_still_served_at_the_exact_expiry_instant() -> None:
    async def scenario() -> None:
        runtime, _, expires_at = await _armed_bootstrap()
        settings = await runtime.async_get_settings_response(requested_at=expires_at)
        assert settings != {}
        assert runtime.bootstrap_status == "settings_served"
        auto = await runtime.async_get_auto_mode_response(requested_at=expires_at)
        assert auto != {}
        assert runtime.bootstrap_status == "fetch_unlocked"
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_bootstrap_is_cleared_just_after_its_expiry_instant() -> None:
    async def scenario() -> None:
        runtime, saved, expires_at = await _armed_bootstrap()
        assert await runtime.async_get_settings_response(requested_at=expires_at + EPSILON) == {}
        assert runtime.bootstrap_status == "idle"
        assert "bootstrap" not in saved[-1]
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_clear_expired_bootstrap_keeps_the_journal_at_the_exact_expiry_instant() -> None:
    async def scenario() -> None:
        runtime, saved, expires_at = await _armed_bootstrap()
        writes = len(saved)
        async with runtime.persistence_lock:
            await runtime._async_clear_expired_bootstrap_locked(expires_at)
        assert runtime.bootstrap_armed_until == expires_at
        assert len(saved) == writes

        async with runtime.persistence_lock:
            await runtime._async_clear_expired_bootstrap_locked(expires_at + EPSILON)
        assert runtime.bootstrap_status == "idle"
        assert len(saved) == writes + 1
        assert "bootstrap" not in saved[-1]
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_expiry_timer_reschedules_before_and_expires_at_the_exact_instant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        runtime, saved, expires_at = await _armed_bootstrap()
        writes = len(saved)

        _freeze_bootstrap_clock(monkeypatch, expires_at - EPSILON)
        await runtime._async_expire_bootstrap()
        assert runtime.bootstrap_status == "armed"
        assert runtime._bootstrap_timer.scheduled
        assert len(saved) == writes

        _freeze_bootstrap_clock(monkeypatch, expires_at)
        await runtime._async_expire_bootstrap()
        assert runtime.bootstrap_status == "idle"
        assert not runtime._bootstrap_timer.scheduled
        assert len(saved) == writes + 1
        assert "bootstrap" not in saved[-1]
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_expiry_after_shutdown_leaves_the_durable_journal_untouched() -> None:
    async def scenario() -> None:
        runtime, saved, _ = await _armed_bootstrap()
        expired = datetime.now(UTC) - timedelta(seconds=1)
        runtime.bootstrap_armed_until = expired
        await runtime.async_shutdown()
        writes = len(saved)

        await runtime._async_expire_bootstrap()
        assert runtime.bootstrap_armed_until == expired
        assert len(saved) == writes

    asyncio.run(scenario())
