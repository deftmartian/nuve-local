"""Tests for push state and liveness behavior."""

from __future__ import annotations

import asyncio
import copy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

import custom_components.nuve_local.runtime.rules as runtime_rules
from custom_components.nuve_local.commands import validated_auto_changes, validated_settings_changes
from custom_components.nuve_local.const import MAX_ALERT_ID, OUTDOOR_MAX_AGE_SECONDS
from custom_components.nuve_local.errors import (
    CommandOutcomeUncertainError,
    CommandTimeoutError,
    ControlNotReadyError,
    ControlStateChangedError,
    PersistenceUnavailableError,
    RuntimeStoppedError,
)
from custom_components.nuve_local.models import NuveMode, NuveState, NuveSystemType
from custom_components.nuve_local.runtime import NuveRuntime, UncertainCommand
from tests.helpers import (
    accept_auto_mode_snapshot,
    accept_partial_settings,
    accept_settings_snapshot,
    attach_memory_persistence,
    ready_runtime,
    settings_upload,
)


def _settings() -> dict[str, object]:
    return settings_upload("00-000-000000")


def _beyond_skew_ago() -> datetime:
    """Return a server time just beyond the production device-clock skew margin.

    Tests of the queue/delivery boundary itself move that synthetic boundary
    into the past instead of patching ``MONITOR_FUTURE_SKEW_SECONDS``, so a
    sample taken "now" is post-boundary at the real 30 s margin.
    """

    return datetime.now(UTC) - timedelta(seconds=runtime_rules.MONITOR_FUTURE_SKEW_SECONDS + 1)


def _age_queue_boundary(runtime: NuveRuntime) -> None:
    pending = runtime._pending_command
    assert pending is not None and not pending.delivered
    pending.queued_at = _beyond_skew_ago()


def test_authenticated_contact_and_expiry_notify_subscribers() -> None:
    async def scenario() -> None:
        runtime = NuveRuntime(serial="00-000-000000")
        notifications = 0

        def listener() -> None:
            nonlocal notifications
            notifications += 1

        runtime.async_subscribe(listener)
        seen_at = datetime(2026, 8, 9, tzinfo=UTC)
        runtime.async_note_authenticated_contact(seen_at)
        assert runtime.state.available is True
        assert runtime.state.last_seen == seen_at

        runtime._async_mark_unavailable()
        assert runtime.state.available is False
        assert notifications == 2
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_last_seen_only_contacts_are_throttled_but_stay_exact() -> None:
    async def scenario() -> None:
        runtime = NuveRuntime(serial="00-000-000000")
        published: list[datetime | None] = []
        runtime.async_subscribe(lambda: published.append(runtime.state.last_seen))
        start = datetime(2026, 8, 9, tzinfo=UTC)

        # First contact makes the device available: published at once.
        runtime.async_note_authenticated_contact(start)
        assert published == [start]

        # Healthy 5 s polls only advance last_seen: exact in memory, not published.
        for seconds in range(5, 60, 5):
            runtime.async_note_authenticated_contact(start + timedelta(seconds=seconds))
            assert runtime.state.last_seen == start + timedelta(seconds=seconds)
            assert runtime.state.available is True
        assert published == [start]

        # Sixty seconds after the last published value, it is published again.
        minute = start + timedelta(seconds=60)
        runtime.async_note_authenticated_contact(minute)
        assert published == [start, minute]

        # A real state change publishes immediately and restarts the window.
        runtime.async_note_authenticated_contact(minute + timedelta(seconds=5))
        assert len(published) == 2
        runtime.async_set_paired()
        assert published[-1] == minute + timedelta(seconds=5)
        runtime.async_note_authenticated_contact(minute + timedelta(seconds=60))
        assert len(published) == 3
        runtime.async_note_authenticated_contact(minute + timedelta(seconds=65))
        assert published[-1] == minute + timedelta(seconds=65)

        # A backwards clock step is published rather than throttled for an hour.
        stepped_back = start - timedelta(hours=1)
        runtime.async_note_authenticated_contact(stepped_back)
        assert published[-1] == stepped_back

        # Reconnecting after the liveness timeout is published at once.
        runtime._async_mark_unavailable()
        assert runtime.state.available is False
        count = len(published)
        reconnect = stepped_back + timedelta(seconds=5)
        runtime.async_note_authenticated_contact(reconnect)
        assert len(published) == count + 1 and published[-1] == reconnect
        assert runtime.state.available is True
        await runtime.async_shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("expiring", ["monitor", "outdoor"])
def test_freshness_expiry_bypasses_last_seen_throttle(expiring: str) -> None:
    """A poll that finds monitor/outdoor freshness changed publishes at once.

    Both freshness properties are derived from wall-clock age with no timer of
    their own, so the 5 s poll is what must surface their expiry. Expiry is
    simulated by ageing the underlying timestamps between two polls that are
    well inside the 60 s last_seen throttle window.
    """

    async def scenario() -> None:
        now = datetime.now(UTC)
        runtime = NuveRuntime(
            serial="00-000-000000",
            last_monitor_upload=now,
            state=NuveState(sample_time=now, records_received=1),
        )
        runtime.async_set_outdoor_temperature(12.5, "Garden", observed_at=now)
        published: list[tuple[bool, bool]] = []
        runtime.async_subscribe(
            lambda: published.append((runtime.monitor_is_fresh, runtime.outdoor_is_fresh))
        )
        start = datetime(2026, 8, 9, tzinfo=UTC)

        runtime.async_note_authenticated_contact(start)
        assert published == [(True, True)]
        runtime.async_note_authenticated_contact(start + timedelta(seconds=5))
        assert published == [(True, True)], "steady-state poll must stay throttled"

        if expiring == "monitor":
            stale = now - timedelta(seconds=runtime_rules.MONITOR_MAX_AGE_SECONDS + 1)
            runtime.last_monitor_upload = stale
            runtime.state = replace(runtime.state, sample_time=stale)
            expected = (False, True)
        else:
            runtime._outdoor.observed_at = now - timedelta(seconds=OUTDOOR_MAX_AGE_SECONDS + 1)
            expected = (True, False)
        assert (runtime.monitor_is_fresh, runtime.outdoor_is_fresh) == expected

        # Still only 10 s after the last publication, yet listeners hear at once.
        runtime.async_note_authenticated_contact(start + timedelta(seconds=10))
        assert published == [(True, True), expected]
        assert runtime.state.last_seen == start + timedelta(seconds=10)

        # The new freshness is now published, so later polls throttle again.
        runtime.async_note_authenticated_contact(start + timedelta(seconds=15))
        assert published == [(True, True), expected]
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_alert_id_reaches_int32_max_exactly_then_wraps_to_one() -> None:
    async def scenario() -> None:
        runtime = NuveRuntime(serial="00-000-000000")
        at = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
        runtime.last_alert_id = MAX_ALERT_ID - 1
        # The exact limit is still a valid Qt int and is emitted unchanged.
        assert runtime.async_record_alert(("temp_high",), received_at=at) == MAX_ALERT_ID
        # The next ID would overflow int32: wrap instead of repeating the limit.
        assert runtime.async_record_alert(("temp_low",), received_at=at) == 1
        assert runtime.last_alert_id == 1
        # After wrapping, the clock-derived ID takes over again.
        assert (
            runtime.async_record_alert(("Unknown",), received_at=at)
            == int(at.timestamp()) - 1_700_000_000
        )
        assert runtime.alert_count == 3
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_alert_ids_are_positive_int32_and_strictly_increasing() -> None:
    async def scenario() -> None:
        runtime = NuveRuntime(serial="00-000-000000")
        notifications = 0

        def listener() -> None:
            nonlocal notifications
            notifications += 1

        runtime.async_subscribe(listener)
        at = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
        first = runtime.async_record_alert(("temp_high",), received_at=at)
        assert first == int(at.timestamp()) - 1_700_000_000
        # Same second, then a backwards clock step: still strictly increasing.
        assert runtime.async_record_alert(("temp_low",), received_at=at) == first + 1
        earlier = at - timedelta(days=1)
        assert runtime.async_record_alert(("Unknown",), received_at=earlier) == first + 2
        later = at + timedelta(seconds=30)
        assert (
            runtime.async_record_alert(("fan_malfunction", "temp_high"), received_at=later)
            == int(later.timestamp()) - 1_700_000_000
        )
        assert runtime.last_alert_type == "fan_malfunction"
        assert runtime.last_alert_types == ("fan_malfunction", "temp_high")
        assert runtime.last_alert_at == later
        assert runtime.alert_count == 4
        assert notifications == 4

        # A clock before the 2023 epoch still yields a positive ID.
        fresh = NuveRuntime(serial="00-000-000000")
        assert fresh.async_record_alert(("x",), received_at=datetime(2000, 1, 1, tzinfo=UTC)) == 1
        # The ID never leaves the signed 32-bit range Qt's toInt() accepts.
        far = datetime(2100, 1, 1, tzinfo=UTC)
        assert fresh.async_record_alert(("x",), received_at=far) == 2**31 - 1

        assert runtime.async_record_startup_report(received_at=at) == 1
        assert runtime.async_record_startup_report(received_at=later) == 2
        assert runtime.last_startup_report_at == later
        assert notifications == 6
        await runtime.async_shutdown()
        await fresh.async_shutdown()

    asyncio.run(scenario())


def test_monitor_freshness_allows_firmware_hourly_full_snapshot_cadence() -> None:
    now = datetime.now(UTC)
    runtime = NuveRuntime(
        serial="00-000-000000",
        last_monitor_upload=now - timedelta(minutes=69),
        state=NuveState(
            sample_time=now - timedelta(minutes=69),
            records_received=1,
        ),
    )
    assert runtime.monitor_is_fresh is True

    runtime.last_monitor_upload = now - timedelta(minutes=71)
    runtime.state = replace(
        runtime.state,
        sample_time=now - timedelta(minutes=71),
    )
    assert runtime.monitor_is_fresh is False


def test_monitor_updates_merge_without_erasing_prior_fields() -> None:
    async def scenario() -> None:
        prior = datetime.now(UTC) - timedelta(seconds=1)
        runtime = NuveRuntime(
            serial="00-000-000000",
            state=NuveState(
                sample_time=prior,
                target_temperature=22.0,
                auto_temperature_low=18.0,
                records_received=2,
            ),
        )
        attach_memory_persistence(runtime)
        now = datetime.now(UTC)

        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=now,
                sample_time=now,
                current_temperature=21.5,
                records_received=3,
            )
        )

        assert runtime.state.current_temperature == 21.5
        assert runtime.state.target_temperature == 22.0
        assert runtime.state.auto_temperature_low == 18.0
        assert runtime.state.records_received == 5
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_settings_command_retries_identically_and_waits_for_telemetry() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        original_target = runtime.state.target_temperature
        command = asyncio.create_task(runtime.async_request_settings_change({"temp": 22.0}))
        await asyncio.sleep(0)

        first = await runtime.async_get_settings_response(requested_at=datetime.now(UTC))
        second = await runtime.async_get_settings_response(requested_at=datetime.now(UTC))
        assert first["temp"] == 22.0
        assert first["setting"]["command"] == "push_live_data"
        assert second == first
        assert runtime.state.target_temperature == original_target
        assert not command.done()

        upload = _settings()
        upload["temp"] = 22.0
        accept_settings_snapshot(runtime, upload, received_at=datetime.now(UTC))
        assert not command.done()

        await asyncio.sleep(0.002)
        confirmed_at = datetime.now(UTC)
        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=confirmed_at,
                sample_time=confirmed_at,
                monitor_is_sync=True,
                current_temperature=21.2,
                target_temperature=22.00001,
                target_humidity=40.0,
                auto_temperature_low=19.0,
                auto_temperature_high=23.0,
                system_type=NuveSystemType.HEAT_PUMP,
                mode=NuveMode.HEAT,
                schedule_type=9,
                records_received=1,
            )
        )
        await command
        assert runtime.state.target_temperature == pytest.approx(22.00001)
        assert runtime.command_status == "idle"
        assert runtime.live_data_command_time == first["setting"]["last_update"]
        canonical = await runtime.async_get_settings_response(requested_at=datetime.now(UTC))
        assert canonical["setting"]["command_time"] == first["setting"]["last_update"]
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_consecutive_settings_commands_keep_full_authority_after_coherent_echo() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        prior_upload = runtime.last_settings_upload

        for target in (22.0, 21.0):
            command = asyncio.create_task(runtime.async_request_settings_change({"temp": target}))
            await asyncio.sleep(0)
            delivered = await runtime.async_get_settings_response(requested_at=datetime.now(UTC))
            assert delivered["temp"] == target
            assert runtime.uncertain_command is not None

            await asyncio.sleep(0.002)
            upload = copy.deepcopy(runtime.settings_snapshot)
            assert upload is not None
            upload["temp"] = target
            accept_settings_snapshot(
                runtime,
                upload,
                received_at=datetime.now(UTC),
            )
            assert runtime.authoritative_control_monitor_seen is True
            assert runtime.last_settings_upload == prior_upload
            assert not command.done()

            await asyncio.sleep(0.002)
            confirmed_at = datetime.now(UTC)
            await runtime.async_process_monitor_state(
                NuveState(
                    available=True,
                    last_seen=confirmed_at,
                    sample_time=confirmed_at,
                    target_temperature=target,
                    records_received=1,
                )
            )
            await command
            assert runtime.state.target_temperature == target
            assert runtime.authoritative_control_monitor_seen is True
            assert runtime.can_enable_control is True
            assert runtime.control_ready is True

        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_consecutive_auto_commands_keep_full_authority_after_coherent_echo() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        prior_upload = runtime.last_auto_mode_upload

        for changes in ({"auto_temp_low": 20.0}, {"auto_temp_high": 24.0}):
            command = asyncio.create_task(runtime.async_request_auto_mode_change(changes))
            await asyncio.sleep(0)
            delivered = await runtime.async_get_auto_mode_response(requested_at=datetime.now(UTC))
            assert all(delivered[key] == value for key, value in changes.items())
            assert runtime.uncertain_command is not None

            await asyncio.sleep(0.002)
            upload = copy.deepcopy(runtime.auto_mode_snapshot)
            assert upload is not None
            upload.update(changes)
            accept_auto_mode_snapshot(
                runtime,
                {**upload, "is_active": False, "mode": "heating"},
                received_at=datetime.now(UTC),
            )
            assert runtime.authoritative_control_monitor_seen is True
            assert runtime.last_auto_mode_upload == prior_upload
            assert not command.done()

            await asyncio.sleep(0.002)
            confirmed_at = datetime.now(UTC)
            await runtime.async_process_monitor_state(
                NuveState(
                    available=True,
                    last_seen=confirmed_at,
                    sample_time=confirmed_at,
                    auto_temperature_low=changes.get("auto_temp_low"),
                    auto_temperature_high=changes.get("auto_temp_high"),
                    records_received=1,
                )
            )
            await command
            assert runtime.authoritative_control_monitor_seen is True
            assert runtime.can_enable_control is True
            assert runtime.control_ready is True

        trace = runtime.sanitized_event_trace
        block_reasons = [
            item["result"] for item in trace if item["event"] == "control_block_reason"
        ]
        assert "command_queued_awaiting_fetch" in block_reasons
        assert "command_delivered_awaiting_confirmation" in block_reasons
        assert block_reasons[-1] == "ready"
        assert any(
            item["event"] == "upload_echo"
            and item["family"] == "auto"
            and item["result"] == "expected_command"
            for item in trace
        )
        completed = [
            item for item in trace if item["event"] == "command" and item["result"] == "confirmed"
        ]
        assert len(completed) == 2
        assert all(isinstance(item["duration_ms"], int) for item in completed)
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_same_second_monitor_confirms_after_coherent_post_delivery_echo() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        command = asyncio.create_task(runtime.async_request_settings_change({"temp": 22.0}))
        await asyncio.sleep(0)
        delivered_at = datetime.now(UTC) - timedelta(seconds=1)
        # This scenario runs on a synthetic clock one second behind the setup
        # uploads; move both upload boundaries back with it.
        runtime.last_settings_upload = delivered_at - timedelta(seconds=1)
        runtime.last_auto_mode_upload = delivered_at - timedelta(seconds=1)
        runtime.state = replace(
            runtime.state,
            sample_time=delivered_at.replace(microsecond=0) - timedelta(seconds=1),
        )
        await runtime.async_get_settings_response(requested_at=delivered_at)

        echo_received_at = delivered_at + timedelta(milliseconds=50)
        upload = copy.deepcopy(runtime.settings_snapshot)
        assert upload is not None
        upload["temp"] = 22.0
        accept_settings_snapshot(runtime, upload, received_at=echo_received_at)
        pending = runtime._pending_command
        assert pending is not None
        assert pending.coherent_echo_received_at == echo_received_at

        sample_time = delivered_at.replace(microsecond=0)
        monitor_received_at = echo_received_at + timedelta(milliseconds=50)
        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=monitor_received_at,
                sample_time=sample_time,
                target_temperature=22.0,
                records_received=1,
            )
        )

        await command
        assert runtime.state.target_temperature == 22.0
        assert runtime.uncertain_command is None
        assert runtime.control_ready is True
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_same_second_monitor_without_post_delivery_echo_remains_unconfirmed() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime(timeout=0.01)
        command = asyncio.create_task(runtime.async_request_settings_change({"temp": 22.0}))
        await asyncio.sleep(0)
        delivered_at = datetime.now(UTC) - timedelta(seconds=1)
        runtime.state = replace(
            runtime.state,
            sample_time=delivered_at.replace(microsecond=0) - timedelta(seconds=1),
        )
        await runtime.async_get_settings_response(requested_at=delivered_at)

        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=delivered_at + timedelta(milliseconds=100),
                sample_time=delivered_at.replace(microsecond=0),
                target_temperature=22.0,
                records_received=1,
            )
        )

        with pytest.raises(CommandOutcomeUncertainError):
            await command
        assert runtime.uncertain_command is not None
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_uncertainty_error_wins_over_generic_readiness_failure() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        runtime.authoritative_control_monitor_seen = False
        runtime.uncertain_command = UncertainCommand(
            kind="settings",
            desired={"temp": 22.0},
            delivered_at=datetime.now(UTC),
        )

        with pytest.raises(CommandOutcomeUncertainError):
            await runtime.async_request_settings_change({"temp": 22.0})
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_post_delivery_settings_echo_with_unrelated_drift_revokes_authority() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        command = asyncio.create_task(runtime.async_request_settings_change({"temp": 22.0}))
        await asyncio.sleep(0)
        await runtime.async_get_settings_response(requested_at=datetime.now(UTC))

        await asyncio.sleep(0.002)
        upload = copy.deepcopy(runtime.settings_snapshot)
        assert upload is not None
        upload["temp"] = 22.0
        upload["system"]["heat_min_on_time"] = 6.0
        changed_at = datetime.now(UTC)
        accept_settings_snapshot(runtime, upload, received_at=changed_at)

        assert runtime.authoritative_control_monitor_seen is False
        assert runtime.last_settings_upload == changed_at
        assert runtime.can_enable_control is False
        await runtime.async_shutdown()
        with pytest.raises(RuntimeStoppedError):
            await command

    asyncio.run(scenario())


def test_fan_command_confirms_from_durable_post_delivery_full_settings_upload() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        desired_fan = {"mode": 1, "workingPerHour": 40}
        command = asyncio.create_task(runtime.async_request_settings_change({"fan": desired_fan}))
        await asyncio.sleep(0)

        response = await runtime.async_get_settings_response(requested_at=datetime.now(UTC))
        assert response["fan"] == desired_fan
        assert runtime.uncertain_command is not None
        assert not command.done()

        await asyncio.sleep(0.002)
        received_at = datetime.now(UTC)
        upload = _settings()
        upload["fan"] = desired_fan
        revision, candidate = runtime.prepare_settings_snapshot(upload, received_at=received_at)
        assert "uncertain_command" not in candidate
        runtime.async_accept_settings_snapshot(
            upload,
            received_at=received_at,
            prepared_revision=revision,
        )

        await command
        assert runtime.settings_snapshot is not None
        assert runtime.settings_snapshot["fan"] == desired_fan
        assert runtime.uncertain_command is None
        assert runtime.authoritative_control_monitor_seen is True
        assert runtime.can_enable_control is True
        await runtime.async_shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "changes",
    [
        {"temp": 22.0},
        {"mode_id": 5},
        {"fan": {"mode": 1, "workingPerHour": 40}},
        {"backlight": {"on": False}},
        {"settings": {"brightness": 99}},
    ],
)
def test_settings_commands_fail_closed_while_schedule_active(
    changes: dict[str, Any],
) -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        runtime.state = replace(runtime.state, schedule_type=2)

        with pytest.raises(ControlNotReadyError):
            await runtime.async_request_settings_change(changes)

        assert runtime._pending_command is None
        assert runtime.uncertain_command is None
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_settings_command_is_withdrawn_if_schedule_activates_before_fetch() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        command = asyncio.create_task(runtime.async_request_settings_change({"temp": 22.0}))
        await asyncio.sleep(0)
        runtime.state = replace(runtime.state, schedule_type=2)

        response = await runtime.async_get_settings_response(requested_at=datetime.now(UTC))

        assert not {
            "temp",
            "mode_id",
            "fan",
            "system",
            "schedule",
            "schedule2",
        }.intersection(response)
        with pytest.raises(ControlNotReadyError):
            await command
        assert runtime._pending_command is None
        assert runtime.uncertain_command is None
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_active_schedule_poll_uses_nonapplying_preservation_response() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        runtime.state = replace(runtime.state, schedule_type=1)
        expected_command_time = runtime.live_data_command_time

        response = await runtime.async_get_settings_response(requested_at=datetime.now(UTC))

        assert response["hold"] is False
        assert response["hold_period"] == {}
        assert response["setting"]["command"] == "push_live_data"
        assert response["setting"]["command_time"] == expected_command_time
        assert not {
            "temp",
            "mode_id",
            "fan",
            "system",
            "schedule",
            "schedule2",
        }.intersection(response)
        assert runtime.can_enable_control is True
        assert runtime.control_ready is False
        assert runtime.control_block_reason == "schedule_active"
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_active_schedule_upload_does_not_replace_effective_monitor_target() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        runtime.state = replace(
            runtime.state,
            schedule_type=1,
            target_temperature=24.0,
        )
        upload = _settings()
        upload["temp"] = 22.0

        accept_settings_snapshot(runtime, upload, received_at=datetime.now(UTC))

        assert runtime.settings_snapshot is not None
        assert runtime.settings_snapshot["temp"] == 22.0
        assert runtime.state.target_temperature == 24.0

        response = await runtime.async_get_settings_response(requested_at=datetime.now(UTC))
        assert not {
            "temp",
            "mode_id",
            "fan",
            "system",
            "schedule",
            "schedule2",
        }.intersection(response)
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_fan_command_fails_closed_without_schedule_authority() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        runtime.state = replace(runtime.state, schedule_type=None)

        with pytest.raises(ControlNotReadyError):
            await runtime.async_request_settings_change({"fan": {"mode": 1, "workingPerHour": 40}})

        assert runtime._pending_command is None
        assert runtime.uncertain_command is None
        await runtime.async_shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("schedule_type", "reason"),
    [
        (2, "schedule_active"),
        (None, "schedule_unknown"),
    ],
)
def test_auto_commands_fail_closed_without_confirmed_noschedule(
    schedule_type: int | None,
    reason: str,
) -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        runtime.state = replace(runtime.state, schedule_type=schedule_type)

        assert runtime.can_enable_control is True
        assert runtime.control_ready is False
        assert runtime.control_block_reason == reason
        with pytest.raises(ControlNotReadyError):
            await runtime.async_request_auto_mode_change({"auto_temp_low": 20.0})

        assert runtime._pending_command is None
        assert runtime.uncertain_command is None
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_auto_command_is_withdrawn_if_schedule_activates_before_fetch() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        command = asyncio.create_task(
            runtime.async_request_auto_mode_change({"auto_temp_low": 20.0})
        )
        await asyncio.sleep(0)
        runtime.state = replace(runtime.state, schedule_type=2)

        response = await runtime.async_get_auto_mode_response(requested_at=datetime.now(UTC))

        assert response["auto_temp_low"] == 19.0
        assert response["auto_temp_high"] == 23.0
        with pytest.raises(ControlNotReadyError):
            await command
        assert runtime._pending_command is None
        assert runtime.uncertain_command is None
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_settings_command_does_not_send_body_if_schedule_activates_during_persist() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        original = runtime._persistence.listener

        async def persist_and_activate(candidate: dict[str, Any]) -> None:
            runtime.state = replace(runtime.state, schedule_type=2)
            assert original is not None
            await original(candidate)

        runtime.async_set_persistence_listener(persist_and_activate)
        command = asyncio.create_task(runtime.async_request_settings_change({"temp": 22.0}))
        await asyncio.sleep(0)

        sent: list[dict[str, Any]] = []

        async def capture_sender(body: dict[str, Any]) -> None:
            sent.append(body)

        response = await runtime.async_get_settings_response(
            requested_at=datetime.now(UTC),
            response_sender=capture_sender,
        )
        assert sent == []
        assert "temp" not in response
        # No byte left the server, so the write-ahead journal is withdrawn and
        # the caller learns the command was never sent.
        with pytest.raises(ControlNotReadyError):
            await command
        assert runtime._pending_command is None
        assert runtime.uncertain_command is None
        assert "uncertain_command" not in runtime.persistent_baselines()
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_auto_command_does_not_send_body_if_schedule_activates_during_persist() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        original = runtime._persistence.listener

        async def persist_and_activate(candidate: dict[str, Any]) -> None:
            runtime.state = replace(runtime.state, schedule_type=1)
            assert original is not None
            await original(candidate)

        runtime.async_set_persistence_listener(persist_and_activate)
        command = asyncio.create_task(
            runtime.async_request_auto_mode_change({"auto_temp_low": 20.0})
        )
        await asyncio.sleep(0)

        sent: list[dict[str, Any]] = []

        async def capture_sender(body: dict[str, Any]) -> None:
            sent.append(body)

        response = await runtime.async_get_auto_mode_response(
            requested_at=datetime.now(UTC),
            response_sender=capture_sender,
        )
        assert sent == []
        assert response["auto_temp_low"] == 19.0
        assert response["auto_temp_high"] == 23.0
        with pytest.raises(ControlNotReadyError):
            await command
        assert runtime._pending_command is None
        assert runtime.uncertain_command is None
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_auto_command_succeeds_under_confirmed_noschedule() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        assert runtime.control_ready is True
        assert runtime.control_block_reason == "ready"
        assert runtime.schedule_authority_block_reason is None

        command = asyncio.create_task(
            runtime.async_request_auto_mode_change({"auto_temp_low": 20.0})
        )
        await asyncio.sleep(0)
        response = await runtime.async_get_auto_mode_response(requested_at=datetime.now(UTC))
        assert response["auto_temp_low"] == 20.0
        assert response["auto_temp_high"] == 23.0
        await asyncio.sleep(0.002)
        upload = {
            "auto_temp_low": 20.0,
            "auto_temp_high": 23.0,
            "is_active": False,
            "mode": "heating",
        }
        accept_auto_mode_snapshot(runtime, upload, received_at=datetime.now(UTC))
        confirmed_at = datetime.now(UTC)
        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=confirmed_at,
                sample_time=confirmed_at,
                auto_temperature_low=20.0,
                records_received=1,
            )
        )
        await command
        assert runtime.auto_mode_snapshot is not None
        assert runtime.auto_mode_snapshot["auto_temp_low"] == 20.0
        assert runtime.uncertain_command is None
        assert runtime.control_ready is True
        await runtime.async_shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "fan",
    [
        {"mode": 3, "workingPerHour": 30},
        {"mode": 1, "workingPerHour": 9},
        {"mode": 1, "workingPerHour": 61},
        {"mode": 1, "workingPerHour": 30.5},
        {"mode": True, "workingPerHour": 30},
    ],
)
def test_fan_command_rejects_values_outside_exact_firmware_contract(
    fan: dict[str, object],
) -> None:
    with pytest.raises(ControlNotReadyError):
        validated_settings_changes({"fan": fan})


def test_command_boundaries_reject_unproven_fractional_celsius_setpoints() -> None:
    with pytest.raises(ControlNotReadyError):
        validated_settings_changes({"temp": 21.5})
    with pytest.raises(ControlNotReadyError):
        validated_auto_changes({"auto_temp_low": 19.5})


def test_post_queue_local_settings_change_is_rebased_instead_of_overwritten() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        command = asyncio.create_task(runtime.async_request_settings_change({"temp": 22.0}))
        await asyncio.sleep(0.002)
        _age_queue_boundary(runtime)
        changed_at = datetime.now(UTC)

        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=changed_at,
                sample_time=changed_at,
                target_temperature=20.5,
                records_received=1,
            )
        )

        with pytest.raises(ControlStateChangedError):
            await command
        assert runtime.settings_snapshot is not None
        assert runtime.settings_snapshot["temp"] == 20.5
        assert runtime.uncertain_outcome is False
        response = await runtime.async_get_settings_response(requested_at=datetime.now(UTC))
        assert response["temp"] == 20.5
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_post_queue_matching_monitor_completes_without_delivery() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        command = asyncio.create_task(runtime.async_request_settings_change({"temp": 22.0}))
        await asyncio.sleep(0.002)
        _age_queue_boundary(runtime)
        changed_at = datetime.now(UTC)

        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=changed_at,
                sample_time=changed_at,
                target_temperature=22.0,
                records_received=1,
            )
        )

        await command
        assert runtime.settings_snapshot is not None
        assert runtime.settings_snapshot["temp"] == 22.0
        assert runtime.uncertain_outcome is False
        assert runtime.command_status == "idle"
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_post_queue_matching_auto_monitor_completes_without_delivery() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        await runtime.async_get_auto_mode_response(requested_at=datetime.now(UTC))
        command = asyncio.create_task(
            runtime.async_request_auto_mode_change({"auto_temp_low": 20.0})
        )
        await asyncio.sleep(0.002)
        _age_queue_boundary(runtime)
        changed_at = datetime.now(UTC)

        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=changed_at,
                sample_time=changed_at,
                auto_temperature_low=20.0,
                records_received=1,
            )
        )

        await command
        assert runtime.auto_mode_snapshot == {
            "auto_temp_low": 20.0,
            "auto_temp_high": 23.0,
        }
        assert runtime.uncertain_outcome is False
        assert runtime.command_status == "idle"
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_nonzero_queue_skew_barrier_rejects_early_monitor_evidence(
    monkeypatch: Any,
) -> None:
    async def scenario() -> None:
        monkeypatch.setattr(runtime_rules, "MONITOR_FUTURE_SKEW_SECONDS", 2)
        runtime = await ready_runtime()
        command = asyncio.create_task(runtime.async_request_settings_change({"temp": 22.0}))
        await asyncio.sleep(0)
        pending = runtime._pending_command
        assert pending is not None

        early_at = datetime.now(UTC)
        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=early_at,
                sample_time=early_at,
                target_temperature=22.0,
                records_received=1,
            )
        )
        assert not command.done()
        assert runtime.settings_snapshot is not None
        assert runtime.settings_snapshot["temp"] == 21.5

        pending.queued_at -= timedelta(seconds=3)
        accepted_at = datetime.now(UTC)
        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=accepted_at,
                sample_time=accepted_at,
                target_temperature=22.0,
                records_received=1,
            )
        )
        await command
        assert runtime.settings_snapshot["temp"] == 22.0
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_response_sender_disconnect_retains_write_ahead_uncertainty() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime(timeout=0.05)
        command = asyncio.create_task(runtime.async_request_settings_change({"temp": 22.0}))
        await asyncio.sleep(0)

        async def disconnected_sender(body: dict[str, Any]) -> None:
            assert body["temp"] == 22.0
            raise ConnectionResetError("synthetic client disconnect")

        with pytest.raises(ConnectionResetError):
            await runtime.async_get_settings_response(
                requested_at=datetime.now(UTC), response_sender=disconnected_sender
            )
        assert runtime.uncertain_command is not None
        assert runtime.uncertain_command.delivered_at is None
        assert runtime.uncertain_command.journaled_at is not None
        # The command is withdrawn at once rather than silently re-sent later.
        assert runtime.command_status == "outcome_uncertain"
        with pytest.raises(CommandOutcomeUncertainError):
            await command

        sent: list[dict[str, Any]] = []

        async def capture_sender(body: dict[str, Any]) -> None:
            sent.append(body)

        uncertain = runtime.uncertain_command
        retry = await runtime.async_get_settings_response(
            requested_at=datetime.now(UTC), response_sender=capture_sender
        )
        assert all(body.get("temp") != 22.0 for body in [retry, *sent])
        # The echo cannot apply: it is not newer than the pre-command revision.
        assert uncertain.prior_revision is not None
        assert retry["setting"]["last_update"] <= uncertain.prior_revision
        assert runtime.uncertain_command is uncertain
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_post_queue_local_auto_change_is_rebased_instead_of_overwritten() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        await runtime.async_get_auto_mode_response(requested_at=datetime.now(UTC))
        command = asyncio.create_task(
            runtime.async_request_auto_mode_change({"auto_temp_low": 20.0})
        )
        await asyncio.sleep(0.002)
        _age_queue_boundary(runtime)
        changed_at = datetime.now(UTC)

        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=changed_at,
                sample_time=changed_at,
                auto_temperature_low=18.5,
                records_received=1,
            )
        )

        with pytest.raises(ControlStateChangedError):
            await command
        assert runtime.auto_mode_snapshot == {
            "auto_temp_low": 18.5,
            "auto_temp_high": 23.0,
        }
        assert runtime.uncertain_outcome is False
        response = await runtime.async_get_auto_mode_response(requested_at=datetime.now(UTC))
        assert response["auto_temp_low"] == 18.5
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_settings_confirmation_preserves_newer_device_state_and_delivery_payload() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        command = asyncio.create_task(runtime.async_request_settings_change({"temp": 22.0}))
        await asyncio.sleep(0)
        delivered_at = _beyond_skew_ago()
        first = await runtime.async_get_settings_response(requested_at=delivered_at)

        assert runtime.settings_snapshot is not None
        system = dict(runtime.settings_snapshot["system"])
        system["heat_min_on_time"] = 6.0
        await asyncio.sleep(0.002)
        accept_partial_settings(runtime, "system", system, received_at=datetime.now(UTC))
        # A changed installer push is a device-local edit: full-monitor
        # authority is revoked until a newer complete monitor snapshot.
        assert runtime.authoritative_control_monitor_seen is False
        await asyncio.sleep(0.002)
        changed_at = datetime.now(UTC)
        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=changed_at,
                sample_time=changed_at,
                monitor_is_sync=True,
                current_temperature=21.2,
                target_temperature=21.5,
                target_humidity=40.0,
                auto_temperature_low=19.0,
                auto_temperature_high=23.0,
                system_type=NuveSystemType.HEAT_PUMP,
                mode=NuveMode.COOL,
                schedule_type=9,
                records_received=1,
            )
        )

        retry = await runtime.async_get_settings_response(requested_at=datetime.now(UTC))
        assert retry == first
        assert not command.done()

        await asyncio.sleep(0.002)
        confirmed_at = datetime.now(UTC)
        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=confirmed_at,
                sample_time=confirmed_at,
                target_temperature=22.0,
                records_received=1,
            )
        )
        await command
        assert runtime.settings_snapshot is not None
        assert runtime.settings_snapshot["temp"] == 22.0
        assert runtime.settings_snapshot["mode_id"] == int(NuveMode.COOL)
        assert runtime.settings_snapshot["system"]["heat_min_on_time"] == 6.0
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_auto_confirmation_preserves_newer_bound_and_immutable_delivery() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        await runtime.async_get_auto_mode_response(requested_at=datetime.now(UTC))
        command = asyncio.create_task(
            runtime.async_request_auto_mode_change({"auto_temp_low": 20.0})
        )
        await asyncio.sleep(0)
        delivered_at = _beyond_skew_ago()
        first = await runtime.async_get_auto_mode_response(requested_at=delivered_at)

        await asyncio.sleep(0.002)
        changed_at = datetime.now(UTC)
        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=changed_at,
                sample_time=changed_at,
                auto_temperature_high=24.0,
                records_received=1,
            )
        )
        retry = await runtime.async_get_auto_mode_response(requested_at=datetime.now(UTC))
        assert retry == first

        await asyncio.sleep(0.002)
        accept_auto_mode_snapshot(
            runtime,
            {
                "auto_temp_low": 19.0,
                "auto_temp_high": 24.0,
                "is_active": False,
                "mode": "heating",
            },
            received_at=datetime.now(UTC),
        )
        await asyncio.sleep(0.002)
        confirmed_at = datetime.now(UTC)
        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=confirmed_at,
                sample_time=confirmed_at,
                monitor_is_sync=True,
                current_temperature=21.2,
                target_temperature=21.5,
                auto_temperature_low=20.0,
                auto_temperature_high=24.0,
                mode=NuveMode.HEAT,
                schedule_type=9,
                records_received=1,
            )
        )
        await command
        assert runtime.auto_mode_snapshot == {
            "auto_temp_low": 20.0,
            "auto_temp_high": 24.0,
        }
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_command_timeout_distinguishes_not_delivered_from_uncertain() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime(timeout=0.01)
        persisted = attach_memory_persistence(runtime)
        runtime.last_settings_poll = None

        # A prior poll is not authority and must not create a narrow command
        # window. Fresh canonical monitor state permits queueing; without a new
        # authenticated device fetch, the command remains entirely local and
        # times out without an uncertainty journal.
        assert runtime.can_enable_control is True
        assert runtime.control_ready is True
        with pytest.raises(CommandTimeoutError):
            await runtime.async_request_settings_change({"temp": 22.0})
        assert runtime.uncertain_outcome is False
        assert runtime.settings_snapshot is not None
        assert runtime.settings_snapshot["temp"] == 21.5

        task = asyncio.create_task(runtime.async_request_settings_change({"temp": 22.0}))
        await asyncio.sleep(0)
        assert runtime._pending_command is not None
        assert runtime._pending_command.delivered is False
        assert runtime.uncertain_command is None
        await runtime.async_get_settings_response(requested_at=datetime.now(UTC))
        with pytest.raises(CommandOutcomeUncertainError):
            await task
        assert runtime.uncertain_outcome is True
        assert persisted[-1]["uncertain_command"]["kind"] == "settings"

        accept_settings_snapshot(runtime, _settings(), received_at=datetime.now(UTC))
        assert runtime.uncertain_outcome is True
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_full_monitor_sync_resets_missing_monitor_fields() -> None:
    async def scenario() -> None:
        prior = datetime.now(UTC) - timedelta(seconds=1)
        runtime = NuveRuntime(
            serial="00-000-000000",
            state=NuveState(
                sample_time=prior,
                current_temperature=21.0,
                target_humidity=45.0,
            ),
        )
        attach_memory_persistence(runtime)
        now = datetime.now(UTC)

        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=now,
                sample_time=now,
                monitor_is_sync=True,
                current_temperature=22.0,
                records_received=1,
            )
        )

        assert runtime.state.current_temperature == 22.0
        assert runtime.state.target_humidity is None
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_explicit_bootstrap_unlocks_fetch_without_inventing_settings() -> None:
    async def scenario() -> None:
        runtime = NuveRuntime(
            serial="00-000-000000",
            paired=True,
            state=NuveState(available=True),
            bootstrap_firmware_version="1.5.7.4",
            bootstrap_technician_url="https://contractor.invalid/preserved",
            bootstrap_metadata_confirmed=True,
            bootstrap_no_update_confirmed=True,
        )
        attach_memory_persistence(runtime)
        now = datetime.now(UTC)
        runtime.last_monitor_upload = now
        runtime.state = NuveState(
            available=True, last_seen=now, sample_time=now, records_received=1
        )

        await runtime.async_arm_baseline_bootstrap(armed_at=now)
        settings = await runtime.async_get_settings_response(requested_at=now)
        auto = await runtime.async_get_auto_mode_response(requested_at=now)

        assert runtime.bootstrap_status == "fetch_unlocked"
        assert settings["hold"] is False
        assert settings["hold_period"] == {}
        assert settings["setting"] == {"last_update": settings["setting"]["last_update"]}
        assert auto["auto_temp_low"] == {}
        assert auto["auto_temp_high"] == {}
        assert not runtime.has_settings_baseline
        assert await runtime.async_get_settings_response(requested_at=now) == {}
        assert await runtime.async_get_auto_mode_response(requested_at=now) == {}

        accept_settings_snapshot(runtime, _settings(), received_at=now + timedelta(seconds=1))
        assert runtime.bootstrap_status == "complete"
        assert runtime.has_settings_baseline
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_private_baselines_restore_without_marking_device_available() -> None:
    async def scenario() -> None:
        source = await ready_runtime()
        now = datetime.now(UTC)
        await source.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=now,
                sample_time=now,
                monitor_is_sync=True,
                auto_temperature_low=19.0,
                auto_temperature_high=23.0,
            )
        )
        persisted = source.persistent_baselines()

        restored = NuveRuntime(serial="00-000-000000", paired=True)
        restored.async_restore_persistent_baselines(persisted)

        assert restored.has_settings_baseline
        assert restored.has_auto_mode_baseline
        assert restored.state.target_temperature == 21.5
        assert restored.state.current_temperature is None
        assert restored.state.current_humidity is None
        assert restored.current_temperature_observed_at is None
        assert restored.current_temperature_source is None
        assert restored.state.auto_temperature_low == 19.0
        assert restored.state.auto_temperature_high == 23.0
        assert restored.state.available is False
        assert restored.live_data_command_time == restored.settings_revision
        await source.async_shutdown()
        await restored.async_shutdown()

    asyncio.run(scenario())


def test_room_temperature_uses_newest_observation_across_upload_families() -> None:
    async def scenario() -> None:
        runtime = NuveRuntime(serial="00-000-000000")
        monitor_time = datetime.now(UTC)
        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=monitor_time,
                sample_time=monitor_time,
                current_temperature=24.0,
                records_received=1,
            )
        )
        assert runtime.current_temperature_source == "monitor"

        sensor_time = monitor_time + timedelta(seconds=2)
        runtime.async_accept_current_sensors(
            {"current_temp": "22", "current_humidity": "55", "co2_id": 1},
            received_at=sensor_time,
        )
        assert runtime.state.current_temperature == 22.0
        assert runtime.current_temperature_source == "current_sensors"

        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=sensor_time + timedelta(seconds=1),
                sample_time=monitor_time + timedelta(seconds=1),
                current_temperature=24.0,
                records_received=1,
            )
        )
        assert runtime.state.current_temperature == 22.0
        assert runtime.current_temperature_source == "current_sensors"

        newest_monitor_time = sensor_time + timedelta(seconds=2)
        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=newest_monitor_time,
                sample_time=newest_monitor_time,
                current_temperature=21.5,
                records_received=1,
            )
        )
        assert runtime.state.current_temperature == 21.5
        assert runtime.current_temperature_observed_at == newest_monitor_time
        assert runtime.current_temperature_source == "monitor"
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_nullable_write_ahead_uncertainty_restores_fail_closed() -> None:
    async def scenario() -> None:
        source = await ready_runtime()
        persisted = source.persistent_baselines()
        persisted["uncertain_command"] = {
            "kind": "settings",
            "desired": {"temp": 22.0},
            "delivered_at": None,
            "revision": "2026-08-09 03:00:00",
        }

        restored = NuveRuntime(serial="00-000-000000", paired=True)
        restored.async_restore_persistent_baselines(persisted)

        assert restored.uncertain_kind == "settings"
        assert restored.uncertain_command is not None
        assert restored.uncertain_command.delivered_at is None
        assert restored.can_enable_control is False
        await source.async_shutdown()
        await restored.async_shutdown()

    asyncio.run(scenario())


def test_restored_baselines_require_post_start_full_control_telemetry() -> None:
    async def scenario() -> None:
        source = await ready_runtime()
        persisted = source.persistent_baselines()
        await source.async_shutdown()

        restored = NuveRuntime(
            serial="00-000-000000",
            control_enabled=True,
            paired=True,
            bootstrap_firmware_version="1.5.7.4",
            bootstrap_technician_url="https://contractor.invalid/preserved",
            contractor_url="https://example.invalid",
            bootstrap_metadata_confirmed=True,
            bootstrap_no_update_confirmed=True,
            temp_correction_version=1,
        )
        attach_memory_persistence(restored)
        restored.async_restore_persistent_baselines(persisted)
        now = datetime.now(UTC)
        restored.async_note_authenticated_contact(now)
        restored.async_set_outdoor_temperature(10.0, "Test outdoor", observed_at=now)

        await restored.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=now,
                sample_time=now,
                current_temperature=21.2,
                records_received=1,
            )
        )
        reset = await restored.async_get_settings_response(requested_at=now)
        assert set(reset) == {
            "sn",
            "hold",
            "hold_period",
            "setting",
            "qr_url",
            "messages",
        }
        assert reset["hold_period"] == {}
        assert set(reset["setting"]) == {"last_update"}
        assert reset["qr_url"] == "https://example.invalid"

        wake = await restored.async_get_settings_response(requested_at=now)
        assert set(wake) == set(reset)
        assert wake["hold_period"] == {}
        assert wake["setting"]["command"] == "push_live_data"
        assert wake["setting"]["command_time"] > wake["setting"]["last_update"]
        assert wake["qr_url"] == "https://example.invalid"
        auto_companion = await restored.async_get_auto_mode_response(requested_at=now)
        assert auto_companion == {
            "last_update": restored.auto_mode_revision,
            "auto_temp_low": {},
            "auto_temp_high": {},
        }
        assert await restored.async_get_auto_mode_response(requested_at=now) == {}
        assert restored.authoritative_control_monitor_seen is False
        assert restored.can_enable_control is False

        await asyncio.sleep(0.002)
        full_at = datetime.now(UTC)
        await restored.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=full_at,
                sample_time=full_at,
                monitor_is_sync=True,
                current_temperature=21.2,
                target_temperature=21.5,
                target_humidity=40.0,
                auto_temperature_low=19.0,
                auto_temperature_high=23.0,
                system_type=NuveSystemType.HEAT_PUMP,
                mode=NuveMode.HEAT,
                schedule_type=9,
                records_received=1,
            )
        )
        assert restored.authoritative_control_monitor_seen is True
        assert restored.can_enable_control is True
        await restored.async_shutdown()

    asyncio.run(scenario())


def test_monitor_resync_retries_delivery_and_rotates_wake_command_time() -> None:
    async def scenario() -> None:
        source = await ready_runtime()
        persisted = source.persistent_baselines()
        await source.async_shutdown()

        runtime = NuveRuntime(
            serial="00-000-000000",
            paired=True,
            bootstrap_firmware_version="1.5.7.4",
            bootstrap_technician_url="https://contractor.invalid/preserved",
            bootstrap_metadata_confirmed=True,
            bootstrap_no_update_confirmed=True,
            temp_correction_version=1,
        )
        attach_memory_persistence(runtime)
        runtime.async_restore_persistent_baselines(persisted)
        now = datetime.now(UTC)
        runtime.async_note_authenticated_contact(now)

        async def disconnected_sender(body: dict[str, Any]) -> None:
            assert set(body["setting"]) == {"last_update"}
            raise ConnectionResetError

        with pytest.raises(ConnectionResetError):
            await runtime.async_get_settings_response(
                requested_at=now,
                response_sender=disconnected_sender,
            )
        assert await runtime.async_get_auto_mode_response(requested_at=now) == {}

        reset = await runtime.async_get_settings_response(requested_at=now + timedelta(seconds=1))
        assert set(reset["setting"]) == {"last_update"}
        assert await runtime.async_get_auto_mode_response(
            requested_at=now + timedelta(seconds=1)
        ) == {
            "last_update": runtime.auto_mode_revision,
            "auto_temp_low": {},
            "auto_temp_high": {},
        }
        assert (
            await runtime.async_get_auto_mode_response(requested_at=now + timedelta(seconds=1))
            == {}
        )
        first_wake = await runtime.async_get_settings_response(
            requested_at=now + timedelta(seconds=2)
        )
        second_reset = await runtime.async_get_settings_response(
            requested_at=now + timedelta(seconds=3)
        )
        second_wake = await runtime.async_get_settings_response(
            requested_at=now + timedelta(seconds=4)
        )

        forbidden = {"temp", "mode_id", "fan", "system", "schedule", "schedule2"}
        for response in (reset, first_wake, second_reset, second_wake):
            assert not forbidden.intersection(response)
        assert set(second_reset["setting"]) == {"last_update"}
        assert first_wake["setting"]["command"] == "push_live_data"
        assert second_wake["setting"]["command"] == "push_live_data"
        assert second_wake["setting"]["command_time"] > first_wake["setting"]["command_time"]
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_normal_canonical_echo_requires_exact_firmware_attestations() -> None:
    async def scenario() -> None:
        runtime = NuveRuntime(
            serial="00-000-000000",
            paired=True,
            bootstrap_firmware_version="1.5.7.4",
            bootstrap_technician_url="https://contractor.invalid/preserved",
            bootstrap_metadata_confirmed=True,
            bootstrap_no_update_confirmed=False,
            temp_correction_version=1,
        )
        attach_memory_persistence(runtime)
        now = datetime.now(UTC)
        accept_settings_snapshot(runtime, _settings(), received_at=now)
        accept_auto_mode_snapshot(
            runtime,
            {
                "auto_temp_low": 19.0,
                "auto_temp_high": 23.0,
                "is_active": False,
                "mode": "heating",
            },
            received_at=now,
        )

        assert await runtime.async_get_settings_response(requested_at=now) == {}
        assert await runtime.async_get_auto_mode_response(requested_at=now) == {}

        runtime.bootstrap_no_update_confirmed = True
        runtime.bootstrap_firmware_version = "1.6.1.1"
        assert await runtime.async_get_settings_response(requested_at=now) == {}
        assert await runtime.async_get_auto_mode_response(requested_at=now) == {}

        runtime.bootstrap_firmware_version = "unsupported"
        assert runtime.canonical_metadata_ready is False
        assert await runtime.async_get_settings_response(requested_at=now) == {}

        runtime.bootstrap_firmware_version = "1.5.7.4"
        runtime.temp_correction_version = True
        assert runtime.canonical_metadata_ready is False
        assert await runtime.async_get_settings_response(requested_at=now) == {}

        runtime.temp_correction_version = 1
        reset = await runtime.async_get_settings_response(requested_at=now)
        assert set(reset["setting"]) == {"last_update"}
        wake = await runtime.async_get_settings_response(requested_at=now + timedelta(seconds=1))
        assert wake["setting"]["command"] == "push_live_data"
        assert "temp" not in wake
        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=now,
                sample_time=now,
                monitor_is_sync=True,
                current_temperature=21.2,
                target_temperature=21.5,
                target_humidity=40.0,
                auto_temperature_low=19.0,
                auto_temperature_high=23.0,
                system_type=NuveSystemType.HEAT_PUMP,
                mode=NuveMode.HEAT,
                schedule_type=9,
                records_received=1,
            )
        )
        assert (await runtime.async_get_settings_response(requested_at=now))["temp"] == 21.5
        assert (await runtime.async_get_auto_mode_response(requested_at=now))[
            "auto_temp_low"
        ] == 19.0
        await runtime.async_shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("firmware", "correction_model", "expected"),
    [
        ("1.5.7.4", 2, True),
        ("1.5.7.4", 3, False),
        ("1.5.8", 1, True),
        ("1.5.8", 2, True),
        ("1.5.8", 3, False),
        ("1.5.8", 99, False),
        ("1.5.8", True, False),
        ("1.6.1.1", 3, True),
        ("unsupported", 1, False),
    ],
)
def test_canonical_metadata_uses_exact_firmware_profile(
    firmware: str, correction_model: int, expected: bool
) -> None:
    runtime = NuveRuntime(
        serial="00-000-000000",
        bootstrap_firmware_version=firmware,
        temp_correction_version=correction_model,
    )

    assert runtime.canonical_metadata_ready is expected


def test_recovery_firmware_baseline_requires_exact_version_match() -> None:
    runtime = NuveRuntime(
        serial="00-000-000000",
        paired=True,
        bootstrap_firmware_version="1.5.8",
        bootstrap_technician_url="https://contractor.invalid/preserved",
        bootstrap_metadata_confirmed=True,
        bootstrap_no_update_confirmed=True,
        temp_correction_version=1,
    )
    attach_memory_persistence(runtime)
    accept_settings_snapshot(
        runtime,
        settings_upload("00-000-000000", firmware_version="1.5.8"),
        received_at=datetime.now(UTC),
    )

    assert runtime.baseline_firmware_version == "1.5.8"
    assert runtime.canonical_response_safe is True
    assert runtime.canonical_response_block_reason is None

    runtime.bootstrap_firmware_version = "1.5.7.4"
    assert runtime.canonical_response_safe is False
    assert runtime.canonical_response_block_reason == "firmware_baseline_mismatch"


@pytest.mark.parametrize(
    ("mutation", "reason"),
    [
        (lambda runtime: setattr(runtime, "paired", False), "not_paired"),
        (
            lambda runtime: setattr(runtime, "persistence_fault_latched", True),
            "persistence_fault_latched",
        ),
        (
            lambda runtime: setattr(runtime, "persistence_healthy", False),
            "persistence_unhealthy",
        ),
        (
            lambda runtime: setattr(runtime._persistence, "listener", None),
            "persistence_listener_missing",
        ),
        (
            lambda runtime: setattr(runtime, "settings_snapshot", None),
            "settings_baseline_missing",
        ),
        (
            lambda runtime: setattr(runtime, "bootstrap_metadata_confirmed", False),
            "metadata_not_confirmed",
        ),
        (
            lambda runtime: setattr(runtime, "bootstrap_no_update_confirmed", False),
            "update_state_not_confirmed",
        ),
        (
            lambda runtime: setattr(runtime, "bootstrap_technician_url", None),
            "technician_url_invalid",
        ),
        (
            lambda runtime: setattr(runtime, "bootstrap_firmware_version", "unknown"),
            "firmware_unsupported",
        ),
        (
            lambda runtime: setattr(runtime, "bootstrap_firmware_version", "1.5.8"),
            "firmware_baseline_mismatch",
        ),
        (
            lambda runtime: setattr(runtime, "temp_correction_version", 99),
            "canonical_metadata_invalid",
        ),
    ],
)
def test_canonical_response_block_reason_is_exact(mutation: Any, reason: str) -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        mutation(runtime)
        assert runtime.canonical_response_safe is False
        assert runtime.canonical_response_block_reason == reason
        assert runtime.control_authority_block_reason == reason
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_buffered_monitor_data_cannot_confirm_or_clear_a_delivered_command() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime(timeout=0.03)
        task = asyncio.create_task(runtime.async_request_settings_change({"temp": 22.0}))
        await asyncio.sleep(0)
        delivered_at = _beyond_skew_ago()
        # Keep the delivery-instant samples below acceptable as non-buffered.
        runtime.state = replace(runtime.state, sample_time=delivered_at - timedelta(seconds=1))
        await runtime.async_get_settings_response(requested_at=delivered_at)

        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=delivered_at,
                sample_time=delivered_at,
                monitor_is_sync=True,
                target_temperature=22.0,
                mode=NuveMode.HEAT,
                records_received=1,
            )
        )
        assert runtime.settings_snapshot is not None
        assert runtime.settings_snapshot["temp"] == 21.5
        assert not task.done()
        with pytest.raises(CommandOutcomeUncertainError):
            await task
        assert runtime.uncertain_kind == "settings"
        assert runtime.uncertain_command is not None
        assert runtime.uncertain_command.desired == {"temp": 22.0}
        assert runtime.uncertain_command.delivered_at == delivered_at

        accept_auto_mode_snapshot(
            runtime,
            {
                "auto_temp_low": 19.0,
                "auto_temp_high": 23.0,
                "is_active": False,
                "mode": "heating",
            },
            received_at=delivered_at + timedelta(seconds=1),
        )
        assert runtime.uncertain_kind == "settings"

        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=delivered_at,
                sample_time=delivered_at,
                monitor_is_sync=True,
                target_temperature=22.0,
                mode=NuveMode.HEAT,
                records_received=1,
            )
        )
        assert runtime.uncertain_kind == "settings"

        await asyncio.sleep(0.002)
        authoritative_at = datetime.now(UTC)
        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=authoritative_at,
                sample_time=authoritative_at,
                monitor_is_sync=True,
                target_temperature=22.0,
                mode=NuveMode.HEAT,
                records_received=1,
            )
        )
        assert runtime.uncertain_kind is None
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_first_strictly_post_delivery_monitor_can_confirm_command() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        delivered_at = datetime.now(UTC)
        pending = runtime._queue_command_locked(
            "settings",
            {"temp": 20.0},
            runtime_rules.command_payload(runtime.settings_snapshot, {"temp": 20.0}),
        )
        pending.delivered = True
        pending.delivered_at = delivered_at
        pending.revision = "2026-08-09 22:40:14"
        runtime.uncertain_command = UncertainCommand(
            kind="settings",
            desired={"temp": 20.0},
            delivered_at=delivered_at,
            revision=pending.revision,
        )

        # Within the device-clock future-skew margin a matching sample is not
        # causal proof (same rule as the queue boundary).
        within_skew = delivered_at + timedelta(seconds=10)
        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=within_skew,
                sample_time=within_skew,
                target_temperature=20.0,
                records_received=1,
            )
        )
        assert not pending.future.done()

        beyond_skew = delivered_at + timedelta(
            seconds=runtime_rules.MONITOR_FUTURE_SKEW_SECONDS + 1
        )
        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=beyond_skew,
                sample_time=beyond_skew,
                target_temperature=20.0,
                records_received=1,
            )
        )

        assert pending.future.result() == "confirmed"
        assert runtime.uncertain_command is None
        assert runtime.command_status == "idle"
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_full_monitor_cannot_clear_restored_fan_uncertainty() -> None:
    async def scenario() -> None:
        source = await ready_runtime()
        delivered_at = datetime.now(UTC)
        desired_fan = {"mode": 1, "workingPerHour": 40}
        source.uncertain_command = UncertainCommand(
            kind="settings",
            desired={"fan": desired_fan},
            delivered_at=delivered_at,
            revision="2026-08-09 22:40:14",
        )
        persisted = source.persistent_baselines()
        persisted["uncertain_command"]["delivered_at"] = delivered_at
        await source.async_shutdown()

        runtime = NuveRuntime(serial="00-000-000000", paired=True)
        attach_memory_persistence(runtime)
        runtime.async_restore_persistent_baselines(persisted)
        assert runtime.uncertain_command is not None

        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=delivered_at + timedelta(seconds=10),
                sample_time=delivered_at + timedelta(seconds=10),
                monitor_is_sync=True,
                target_temperature=21.0,
                mode=NuveMode.COOL,
                auto_temperature_low=19.0,
                auto_temperature_high=23.0,
                fan_active=True,
                records_received=1,
            )
        )

        assert runtime.uncertain_command is not None
        assert runtime.uncertain_command.desired == {"fan": desired_fan}

        upload = _settings()
        upload["fan"] = desired_fan
        received_at = delivered_at + timedelta(seconds=20)
        revision, candidate = runtime.prepare_settings_snapshot(upload, received_at=received_at)
        assert "uncertain_command" not in candidate
        runtime.async_accept_settings_snapshot(
            upload,
            received_at=received_at,
            prepared_revision=revision,
        )

        assert runtime.uncertain_command is None
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_command_is_revalidated_when_the_thermostat_fetches_it() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        task = asyncio.create_task(runtime.async_request_settings_change({"temp": 22.0}))
        await asyncio.sleep(0)
        runtime.async_update_state(replace(runtime.state, current_temperature=None))

        response = await runtime.async_get_settings_response(requested_at=datetime.now(UTC))
        assert response == {}
        with pytest.raises(ControlNotReadyError):
            await task
        assert runtime.command_status == "idle"
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_delivery_is_suppressed_if_readiness_changes_during_persistence() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime(timeout=0.2)
        persist_started = asyncio.Event()
        persist_release = asyncio.Event()

        candidates: list[dict[str, Any]] = []

        async def blocking_persist(candidate: dict[str, Any]) -> None:
            candidates.append(candidate)
            if len(candidates) == 1:
                assert candidate["uncertain_command"]["kind"] == "settings"
                persist_started.set()
                await persist_release.wait()

        runtime.async_set_persistence_listener(blocking_persist)
        command = asyncio.create_task(runtime.async_request_settings_change({"temp": 22.0}))
        await asyncio.sleep(0)
        poll = asyncio.create_task(
            runtime.async_get_settings_response(requested_at=datetime.now(UTC))
        )
        await persist_started.wait()
        runtime.async_update_state(replace(runtime.state, current_temperature=None))
        persist_release.set()

        response = await poll
        assert response == {}
        # Nothing was written to the device: the journal is durably withdrawn.
        with pytest.raises(ControlNotReadyError):
            await command
        assert runtime.uncertain_kind is None
        assert "uncertain_command" not in candidates[-1]
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_cancelled_persistence_task_latches_fault_without_committing_monitor() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        assert runtime.settings_snapshot is not None
        assert runtime.settings_snapshot["humidity"] == 40

        async def cancelled_persist(candidate: dict[str, Any]) -> None:
            raise asyncio.CancelledError

        runtime.async_set_persistence_listener(cancelled_persist)
        await asyncio.sleep(0.002)
        changed_at = datetime.now(UTC)
        with pytest.raises(PersistenceUnavailableError):
            await runtime.async_process_monitor_state(
                NuveState(
                    available=True,
                    last_seen=changed_at,
                    sample_time=changed_at,
                    target_humidity=45.0,
                    records_received=1,
                )
            )

        assert runtime.settings_snapshot["humidity"] == 40
        assert runtime.persistence_healthy is False
        assert runtime.persistence_fault_latched is True
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_persistence_failure_logs_sanitized_root_cause(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()

        async def failed_persist(candidate: dict[str, Any]) -> None:
            raise RuntimeError("verified readback failed")

        runtime.async_set_persistence_listener(failed_persist)
        caplog.set_level("ERROR", logger="custom_components.nuve_local.runtime")
        with pytest.raises(PersistenceUnavailableError):
            await runtime._persistence.persist_candidate(runtime.persistent_baselines())

        assert "RuntimeError" in caplog.text
        assert "verified readback failed" in caplog.text
        assert runtime.persistence_fault_latched is True
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_auto_command_requires_telemetry_only_for_fields_that_changed() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        await runtime.async_get_auto_mode_response(requested_at=datetime.now(UTC))
        await runtime.async_request_auto_mode_change(
            {"auto_temp_low": 19.0, "auto_temp_high": 23.0}
        )
        assert runtime.command_status == "idle"

        task = asyncio.create_task(
            runtime.async_request_auto_mode_change({"auto_temp_low": 20.0, "auto_temp_high": 23.0})
        )
        await asyncio.sleep(0)
        delivered_at = _beyond_skew_ago()
        response = await runtime.async_get_auto_mode_response(requested_at=delivered_at)
        assert response["auto_temp_low"] == 20.0
        assert response["auto_temp_high"] == 23.0

        await asyncio.sleep(0.002)
        confirmed_at = datetime.now(UTC)
        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=confirmed_at,
                sample_time=confirmed_at,
                auto_temperature_low=20.0,
                records_received=1,
            )
        )
        await task
        assert runtime.state.auto_temperature_low == 20.0
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_partial_device_preferences_preserve_zip_and_unknown_fields() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        assert runtime.settings_snapshot is not None
        runtime.settings_snapshot["settings"]["futureFirmwareField"] = {"keep": True}
        partial = dict(runtime.settings_snapshot["settings"])
        partial.pop("futureFirmwareField")

        accept_partial_settings(runtime, "settings", partial, received_at=datetime.now(UTC))

        assert "zip" not in runtime.settings_snapshot["settings"]
        assert runtime.settings_snapshot["settings"]["futureFirmwareField"] == {"keep": True}
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_outdoor_weather_fails_closed_without_blocking_basic_hvac_control() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        runtime.async_set_outdoor_temperature(float("nan"), "Bad sensor")
        assert runtime.outdoor_is_fresh is False
        assert runtime.can_enable_control is True

        runtime.async_set_outdoor_temperature(
            10.0,
            "Stale sensor",
            observed_at=datetime.now(UTC) - timedelta(days=1),
        )
        assert runtime.outdoor_is_fresh is False
        assert runtime.can_enable_control is True

        runtime.async_set_outdoor_temperature(
            10.0,
            "Recently reported sensor",
            observed_at=datetime.now(UTC) - timedelta(seconds=899),
        )
        assert runtime.outdoor_is_fresh is True
        runtime.async_set_outdoor_temperature(
            10.0,
            "Expired sensor",
            observed_at=datetime.now(UTC) - timedelta(seconds=901),
        )
        assert runtime.outdoor_is_fresh is False
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_control_block_reason_identifies_queue_and_authority_failures() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime(timeout=0.01)
        assert runtime.control_authority_block_reason is None
        assert runtime.control_block_reason == "ready"

        runtime.authoritative_control_monitor_seen = False
        assert runtime.control_authority_block_reason == "monitor_authority_missing"
        assert runtime.control_block_reason == "monitor_authority_missing"

        runtime.authoritative_control_monitor_seen = True
        command = asyncio.create_task(runtime.async_request_settings_change({"temp": 22.0}))
        await asyncio.sleep(0)
        assert runtime.control_block_reason == "command_queued_awaiting_fetch"

        with pytest.raises(CommandTimeoutError):
            await command
        assert runtime.control_block_reason == "ready"
        await runtime.async_shutdown()

    asyncio.run(scenario())


def _control_ready_oracle(runtime: NuveRuntime) -> bool:
    """Independent statement of the write gate's preconditions."""

    return (
        runtime.control_enabled
        and runtime.control_authority_block_reason is None
        and runtime.schedule_authority_block_reason is None
        and runtime._pending_command is None
        and runtime.uncertain_command is None
    )


def test_control_ready_matches_control_block_reason_in_every_block_state() -> None:
    async def scenario() -> None:
        def pending(runtime: NuveRuntime, *, delivered: bool) -> None:
            runtime._queue_command_locked("settings", {"temp": 22.0}, {"temp": 22.0})
            assert runtime._pending_command is not None
            runtime._pending_command.delivered = delivered

        mutations = {
            "ready": lambda r: None,
            "control_disabled": lambda r: setattr(r, "control_enabled", False),
            "not_paired": lambda r: setattr(r, "paired", False),
            "persistence_fault": lambda r: r._persistence.latch_fault(),
            "persistence_listener_missing": lambda r: setattr(r._persistence, "listener", None),
            "auto_baseline_missing": lambda r: setattr(r, "auto_mode_snapshot", None),
            "monitor_authority_missing": lambda r: setattr(
                r, "authoritative_control_monitor_seen", False
            ),
            "device_unavailable": lambda r: setattr(r, "state", replace(r.state, available=False)),
            "temperature_missing": lambda r: setattr(
                r, "state", replace(r.state, current_temperature=None)
            ),
            "unsupported_mode": lambda r: setattr(r, "state", replace(r.state, mode=None)),
            "schedule_active": lambda r: setattr(r, "state", replace(r.state, schedule_type=2)),
            "schedule_unknown": lambda r: setattr(r, "state", replace(r.state, schedule_type=None)),
            "queued": lambda r: pending(r, delivered=False),
            "delivered": lambda r: pending(r, delivered=True),
            "uncertain": lambda r: setattr(
                r,
                "uncertain_command",
                UncertainCommand(
                    kind="settings", desired={"temp": 22.0}, delivered_at=None, revision="r"
                ),
            ),
        }
        reasons = set()
        for name, mutate in mutations.items():
            runtime = await ready_runtime()
            mutate(runtime)
            reasons.add(runtime.control_block_reason)
            assert runtime.control_ready is _control_ready_oracle(runtime), name
            assert runtime.control_ready is (runtime.control_block_reason == "ready"), name
            assert runtime.canonical_response_safe is (
                runtime.canonical_response_block_reason is None
            ), name
            assert runtime.can_enable_control is (runtime.control_authority_block_reason is None)
            runtime._pending_command = None
            await runtime.async_shutdown()
        assert "ready" in reasons
        assert len(reasons) >= 10

    asyncio.run(scenario())


def test_expired_bootstrap_cannot_serve_either_compatibility_response() -> None:
    async def scenario() -> None:
        runtime = NuveRuntime(
            serial="00-000-000000",
            paired=True,
            state=NuveState(available=True),
            bootstrap_firmware_version="1.5.7.4",
            bootstrap_technician_url="https://contractor.invalid/preserved",
            bootstrap_metadata_confirmed=True,
            bootstrap_no_update_confirmed=True,
        )
        attach_memory_persistence(runtime)
        now = datetime.now(UTC)
        runtime.last_monitor_upload = now
        runtime.state = NuveState(
            available=True, last_seen=now, sample_time=now, records_received=1
        )
        await runtime.async_arm_baseline_bootstrap(armed_at=now)
        expired_at = now + timedelta(seconds=121)

        assert await runtime.async_get_settings_response(requested_at=expired_at) == {}
        assert await runtime.async_get_auto_mode_response(requested_at=expired_at) == {}
        assert runtime.bootstrap_status == "idle"
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_automatic_baseline_capture_arms_once_when_all_gates_become_ready() -> None:
    async def scenario() -> None:
        now = datetime.now(UTC)
        runtime = NuveRuntime(
            serial="00-000-000000",
            paired=True,
            automatic_baseline_capture=True,
            state=NuveState(
                available=True,
                last_seen=now,
                sample_time=now,
                records_received=1,
            ),
            bootstrap_firmware_version="1.5.7.4",
            bootstrap_technician_url="https://contractor.invalid/preserved",
            bootstrap_metadata_confirmed=True,
            bootstrap_no_update_confirmed=True,
        )
        runtime.last_monitor_upload = now
        saved = attach_memory_persistence(runtime)

        for _ in range(10):
            if runtime.bootstrap_status == "armed":
                break
            await asyncio.sleep(0)
        assert runtime.bootstrap_status == "armed"
        assert len(saved) == 1

        runtime.bootstrap_armed_until = datetime.now(UTC) - timedelta(seconds=1)
        await runtime._async_expire_bootstrap()
        await asyncio.sleep(0)
        assert runtime.bootstrap_status == "idle"
        assert len(saved) == 2
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_pre_delivery_monitor_cannot_confirm_streamed_command() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime(timeout=0.5)
        persisted = attach_memory_persistence(runtime)
        sender_started = asyncio.Event()
        sender_release = asyncio.Event()
        sent: list[dict[str, Any]] = []

        async def sender(body: dict[str, Any]) -> None:
            sent.append(body)
            sender_started.set()
            await sender_release.wait()

        command = asyncio.create_task(runtime.async_request_settings_change({"temp": 22.0}))
        await asyncio.sleep(0)
        poll = asyncio.create_task(
            runtime.async_get_settings_response(
                requested_at=datetime.now(UTC), response_sender=sender
            )
        )
        await sender_started.wait()
        assert persisted[-1]["uncertain_command"]["delivered_at"] is None

        generated_before_delivery = datetime.now(UTC)
        buffered_monitor = asyncio.create_task(
            runtime.async_process_monitor_state(
                NuveState(
                    available=True,
                    last_seen=generated_before_delivery,
                    sample_time=generated_before_delivery,
                    target_temperature=22.0,
                    records_received=1,
                )
            )
        )
        await asyncio.sleep(0)
        assert not buffered_monitor.done()

        sender_release.set()
        response = await poll
        await buffered_monitor
        assert sent == [response]
        assert persisted[-1]["uncertain_command"]["delivered_at"] is not None
        assert not command.done()
        pending = runtime._pending_command
        assert pending is not None
        # The buffered record was received before delivery: it is never kept
        # as same-second evidence, so a later coherent echo alone cannot
        # combine with it to confirm the command.
        assert pending.matching_monitor_received_at is None
        await asyncio.sleep(0.002)
        echo = copy.deepcopy(runtime.settings_snapshot)
        assert echo is not None
        echo["temp"] = 22.0
        accept_settings_snapshot(runtime, echo, received_at=datetime.now(UTC))
        assert not command.done()

        # A matching monitor received after the echo, at the production skew,
        # does confirm it.
        await asyncio.sleep(0.002)
        confirmed_at = datetime.now(UTC)
        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=confirmed_at,
                sample_time=confirmed_at,
                target_temperature=22.0,
                records_received=1,
            )
        )
        await command
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_invalid_monitor_auto_pair_never_becomes_canonical() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        persisted = attach_memory_persistence(runtime)
        assert runtime.auto_mode_snapshot == {
            "auto_temp_low": 19.0,
            "auto_temp_high": 23.0,
        }

        await asyncio.sleep(0.002)
        crossed_at = datetime.now(UTC)
        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=crossed_at,
                sample_time=crossed_at,
                auto_temperature_low=24.0,
                records_received=1,
            )
        )
        assert runtime.auto_mode_snapshot == {
            "auto_temp_low": 19.0,
            "auto_temp_high": 23.0,
        }
        assert persisted == []
        assert runtime.can_enable_control is False

        await asyncio.sleep(0.002)
        reversed_at = datetime.now(UTC)
        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=reversed_at,
                sample_time=reversed_at,
                monitor_is_sync=True,
                current_temperature=21.2,
                target_temperature=21.5,
                target_humidity=40.0,
                auto_temperature_low=24.0,
                auto_temperature_high=20.0,
                system_type=NuveSystemType.HEAT_PUMP,
                mode=NuveMode.HEAT,
                records_received=1,
            )
        )
        assert runtime.auto_mode_snapshot == {
            "auto_temp_low": 19.0,
            "auto_temp_high": 23.0,
        }
        assert runtime.authoritative_control_monitor_seen is False
        assert runtime.can_enable_control is False
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_full_monitor_rebases_humidity_and_checks_equipment_type() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        await asyncio.sleep(0.002)
        changed_at = datetime.now(UTC)
        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=changed_at,
                sample_time=changed_at,
                monitor_is_sync=True,
                current_temperature=21.2,
                target_temperature=21.5,
                target_humidity=45.0,
                auto_temperature_low=19.0,
                auto_temperature_high=23.0,
                system_type=NuveSystemType.HEAT_PUMP,
                mode=NuveMode.HEAT,
                records_received=1,
            )
        )
        assert runtime.settings_snapshot is not None
        assert runtime.settings_snapshot["humidity"] == 45.0
        assert runtime.can_enable_control is True

        await asyncio.sleep(0.002)
        mismatch_at = datetime.now(UTC)
        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=mismatch_at,
                sample_time=mismatch_at,
                monitor_is_sync=True,
                current_temperature=21.2,
                target_temperature=21.5,
                target_humidity=45.0,
                auto_temperature_low=19.0,
                auto_temperature_high=23.0,
                system_type=NuveSystemType.TRADITIONAL,
                mode=NuveMode.HEAT,
                records_received=1,
            )
        )
        assert runtime.authoritative_control_monitor_seen is True
        assert runtime.can_enable_control is False

        await asyncio.sleep(0.002)
        missing_at = datetime.now(UTC)
        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=missing_at,
                sample_time=missing_at,
                monitor_is_sync=True,
                current_temperature=21.2,
                target_temperature=21.5,
                target_humidity=45.0,
                auto_temperature_low=19.0,
                auto_temperature_high=23.0,
                mode=NuveMode.HEAT,
                records_received=1,
            )
        )
        assert runtime.authoritative_control_monitor_seen is False
        assert runtime.can_enable_control is False
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_full_settings_get_echo_preserves_live_monitor_authority() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        assert runtime.settings_snapshot is not None
        assert runtime.authoritative_control_monitor_seen is True
        assert runtime.can_enable_control is True
        prior_upload = runtime.last_settings_upload

        # DeviceController saves a complete settings upload after every
        # successful Settings GET. Ambient/report-only values may drift between
        # those requests, but an exact desired/control echo is not a local
        # thermostat change and must not deadlock the next canonical poll.
        echo = copy.deepcopy(runtime.settings_snapshot)
        echo["current_temp"] = "22.1"
        echo["current_humidity"] = "41.5"
        echo["co2_id"] = 2
        echo["system"]["wifiStrength"] = "73"
        accept_settings_snapshot(runtime, echo, received_at=datetime.now(UTC))

        assert runtime.authoritative_control_monitor_seen is True
        assert runtime.last_settings_upload == prior_upload
        assert runtime.can_enable_control is True

        changed = copy.deepcopy(echo)
        changed["system"]["heat_min_on_time"] = 1.0
        changed_at = datetime.now(UTC)
        accept_settings_snapshot(runtime, changed, received_at=changed_at)

        assert runtime.authoritative_control_monitor_seen is False
        assert runtime.last_settings_upload == changed_at
        assert runtime.can_enable_control is False
        await runtime.async_shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("path", "changed_value"),
    [
        (("temp",), 22.0),
        (("humidity",), 41),
        (("hold",), True),
        (("hold_period",), "2030-01-01 00:00:00"),
        (("mode_id",), 1),
        (("fan", "mode"), 1),
        (("fan", "workingPerHour"), 40),
        (("backlight", "on"), False),
        (("backlight", "hue"), 0.5),
        (("backlight", "value"), 0.5),
        (("backlight", "shadeIndex"), 1),
        (("settings", "brightness"), 99),
        (("settings", "brightness_mode"), 1),
        (("settings", "speaker"), 49),
        (("settings", "temperatureUnit"), 1),
        (("settings", "timeFormat"), 0),
        (("settings", "currentTimezone"), "America/Halifax"),
        (("settings", "effectDst"), False),
        (("settings", "sleepModeLogo"), False),
        (("settings", "tofEnabled"), False),
        (("settings", "ledBlinkingEnabled"), False),
        (("settings", "setTimeAuto"), False),
        (("settings", "nightModeEnabled"), True),
        (("settings", "nightModeStart"), "23:00"),
        (("settings", "nightModeEnd"), "07:00"),
        (
            ("sensors",),
            [
                {
                    "name": "Synthetic",
                    "location": "Office",
                    "type": "Wireless",
                    "uid": "synthetic",
                }
            ],
        ),
        (("messages",), [{"id": "synthetic"}]),
        (("system", "type"), "traditional"),
        (("system", "coolStage"), 1),
        (("system", "heatStage"), 3),
        (("system", "heatPumpOBState"), 1),
        (("system", "heatPumpEmergency"), False),
        (("system", "systemRunDelay"), 2),
        (("system", "dualFuelThreshold"), -3),
        (("system", "isAUXAuto"), False),
        (("system", "dualFuelManualHeating"), 1),
        (("system", "dualFuelHeatingModeDefault"), 1),
        (("system", "emergencyMinimumTime"), 3),
        (("system", "auxiliaryHeating"), False),
        (("system", "useAuxiliaryParallelHeatPump"), True),
        (("system", "driveAux1AndETogether"), False),
        (("system", "driveAuxAsEmergency"), False),
        (("system", "runFanWithAuxiliary"), False),
        (("system", "turnAuxOnUnreaching"), 45),
        (("system", "thermostatControlFan"), False),
        (("system", "tempCorrection"), 0.5),
        (("system", "heatingControlByFurnace"), True),
        (("system", "compressorLockout"), True),
        (("system", "overcool"), 0.5),
        (("system", "diffToEngageAux"), 4.0),
        (("system", "heat_dissipation_time"), 1.5),
        (("system", "cool_dissipation_time"), 0.5),
        (("system", "fanWithAccessory"), True),
        (("system", "systemAccessories"), {"wire": "T1PWRD", "mode": 1}),
        (("system", "heat_deadband"), 1.5),
        (("system", "cool_deadband"), 1.5),
        (("system", "aux_lockout"), False),
        (("system", "aux_lockout_threshold"), -3.0),
        (("system", "wifiName"), "different-synthetic-network"),
        (("system", "heat_min_on_time"), 4.0),
        (("system", "cool_min_on_time"), 4.0),
        (("vacation", "min_humidity"), 29.0),
        (("vacation", "max_humidity"), 51.0),
        (("vacation", "min_temp"), 15.0),
        (("vacation", "max_temp"), 23.0),
        (("vacation", "is_enable"), "t"),
        (("firmware", "firmware-version"), "1.6.1.1"),
    ],
)
def test_every_settings_control_field_change_revokes_monitor_authority(
    path: tuple[str, ...], changed_value: object
) -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        assert runtime.settings_snapshot is not None
        changed = copy.deepcopy(runtime.settings_snapshot)
        target: dict[str, Any] = changed
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = changed_value

        changed_at = datetime.now(UTC)
        accept_settings_snapshot(runtime, changed, received_at=changed_at)

        assert runtime.authoritative_control_monitor_seen is False
        assert runtime.last_settings_upload == changed_at
        assert runtime.can_enable_control is False
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_auto_get_echo_preserves_live_monitor_authority() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        assert runtime.authoritative_control_monitor_seen is True
        assert runtime.can_enable_control is True
        prior_upload = runtime.last_auto_mode_upload

        accept_auto_mode_snapshot(
            runtime,
            {
                "auto_temp_low": 19.0,
                "auto_temp_high": 23.0,
                "is_active": False,
                "mode": "heating",
            },
            received_at=datetime.now(UTC),
        )

        assert runtime.authoritative_control_monitor_seen is True
        assert runtime.last_auto_mode_upload == prior_upload
        assert runtime.can_enable_control is True

        changed_at = datetime.now(UTC)
        accept_auto_mode_snapshot(
            runtime,
            {
                "auto_temp_low": 19.0,
                "auto_temp_high": 24.0,
                "is_active": False,
                "mode": "heating",
            },
            received_at=changed_at,
        )

        assert runtime.authoritative_control_monitor_seen is False
        assert runtime.last_auto_mode_upload == changed_at
        assert runtime.can_enable_control is False
        await runtime.async_shutdown()

    asyncio.run(scenario())
