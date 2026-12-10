"""Entities mounted in a real Home Assistant state machine and driven by its services."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from homeassistant.components.light import ATTR_HS_COLOR
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

from custom_components.nuve_local.button import NuveBaselineCaptureButton
from custom_components.nuve_local.commands import (
    expand_settings_changes,
    validated_settings_changes,
)
from custom_components.nuve_local.light import FIXED_SHADE_HUE
from custom_components.nuve_local.models import NuveState
from custom_components.nuve_local.runtime import NuveRuntime
from custom_components.nuve_local.runtime.rules import changed_fields
from tests.ha_harness import (
    SERIAL,
    async_mount,
    async_start_hass,
    async_stop_hass,
    attach_entry,
    entity_id_for,
    record_runtime_requests,
)
from tests.helpers import accept_settings_snapshot, attach_memory_persistence, ready_runtime

DELTA_SENSORS = {
    # key: (system field, native value under test)
    "temperature_correction": ("tempCorrection", -1.5),
    "overcool": ("overcool", 0.5),
    "auxiliary_engagement_difference": ("diffToEngageAux", 5.0),
    "heat_deadband": ("heat_deadband", 1.0),
    "cool_deadband": ("cool_deadband", 1.0),
}


def _state(hass: HomeAssistant, entity_id: str) -> Any:
    state = hass.states.get(entity_id)
    assert state is not None, entity_id
    return state


async def _publish(hass: HomeAssistant, runtime: NuveRuntime) -> None:
    runtime._notify_listeners()
    await hass.async_block_till_done()


def test_fahrenheit_sensors_keep_deltas_unshifted_and_convert_thresholds(tmp_path: Path) -> None:
    async def scenario() -> None:
        hass = await async_start_hass(tmp_path, units=US_CUSTOMARY_SYSTEM)
        runtime = await ready_runtime()
        system = runtime.settings_section("system")
        assert system is not None
        for field, value in DELTA_SENSORS.values():
            system[field] = value
        entry = attach_entry(hass, runtime)
        await async_mount(hass, entry, "sensor", enable_all=True)
        try:
            for key, (_, value) in DELTA_SENSORS.items():
                state = _state(hass, entity_id_for(hass, "sensor", key))
                assert state.attributes["device_class"] == "temperature_delta"
                # A difference has no zero offset: never value * 1.8 + 32.
                assert state.attributes[ATTR_UNIT_OF_MEASUREMENT] == UnitOfTemperature.CELSIUS
                assert float(state.state) == pytest.approx(value)
            for key in ("dual_fuel_threshold", "auxiliary_lockout_threshold"):
                state = _state(hass, entity_id_for(hass, "sensor", key))
                assert state.attributes["device_class"] == "temperature"
                assert state.attributes[ATTR_UNIT_OF_MEASUREMENT] == UnitOfTemperature.FAHRENHEIT
                assert float(state.state) == pytest.approx(28.4)  # -2 C
            current = _state(hass, entity_id_for(hass, "sensor", "current_temperature"))
            assert float(current.state) == pytest.approx(70.16)
        finally:
            await async_stop_hass(hass, runtime)

    asyncio.run(scenario())


def test_last_seen_stays_available_after_the_thermostat_goes_quiet(tmp_path: Path) -> None:
    async def scenario() -> None:
        hass = await async_start_hass(tmp_path)
        runtime = await ready_runtime()
        entry = attach_entry(hass, runtime)
        await async_mount(hass, entry, "sensor")
        last_seen_id = entity_id_for(hass, "sensor", "last_seen")
        current_id = entity_id_for(hass, "sensor", "current_temperature")
        try:
            seen = runtime.state.last_seen
            assert seen is not None
            shown = datetime.fromisoformat(_state(hass, last_seen_id).state)
            assert abs(shown - seen) < timedelta(seconds=1)
            assert _state(hass, current_id).state != STATE_UNAVAILABLE

            # Monitor telemetry goes stale, then the device is marked disconnected.
            runtime.last_monitor_upload = datetime.now(UTC) - timedelta(days=1)
            await _publish(hass, runtime)
            assert runtime.monitor_is_fresh is False
            assert _state(hass, current_id).state == STATE_UNAVAILABLE
            assert _state(hass, last_seen_id).state != STATE_UNAVAILABLE

            runtime.state = replace(runtime.state, available=False)
            await _publish(hass, runtime)
            assert _state(hass, current_id).state == STATE_UNAVAILABLE
            assert datetime.fromisoformat(_state(hass, last_seen_id).state) == shown

            # Without any authenticated contact there is no timestamp to show.
            runtime.state = NuveState()
            await _publish(hass, runtime)
            assert _state(hass, last_seen_id).state == STATE_UNAVAILABLE
        finally:
            await async_stop_hass(hass, runtime)

    asyncio.run(scenario())


def test_binary_sensors_report_runtime_and_device_state(tmp_path: Path) -> None:
    async def scenario() -> None:
        hass = await async_start_hass(tmp_path)
        runtime = await ready_runtime()
        entry = attach_entry(hass, runtime)
        await async_mount(hass, entry, "binary_sensor", enable_all=True)
        try:
            control = _state(hass, entity_id_for(hass, "binary_sensor", "control_ready"))
            assert control.state == STATE_ON
            assert control.attributes["reason"] == "ready"
            hold = _state(hass, entity_id_for(hass, "binary_sensor", "hold_active"))
            assert hold.state == STATE_OFF  # schedule type 9 is "none"
            contractor = entity_id_for(hass, "binary_sensor", "contractor_info_ready")
            assert _state(hass, contractor).state == STATE_OFF
            installer = entity_id_for(hass, "binary_sensor", "auxiliary_heating_configured")
            assert _state(hass, installer).state == STATE_ON

            runtime.state = replace(runtime.state, schedule_type=8, available=False)
            await _publish(hass, runtime)
            # Device telemetry follows the connection; runtime health never hides.
            assert _state(hass, hold.entity_id).state == STATE_UNAVAILABLE
            control = _state(hass, control.entity_id)
            assert control.state == STATE_OFF
            assert control.attributes["reason"] == "device_unavailable"
            assert _state(hass, installer).state == STATE_ON
        finally:
            await async_stop_hass(hass, runtime)

    asyncio.run(scenario())


async def _turn_on(hass: HomeAssistant, entity_id: str, **data: Any) -> None:
    await hass.services.async_call(
        "light", "turn_on", {ATTR_ENTITY_ID: entity_id, **data}, blocking=True
    )


def test_backlight_hs_round_trip_preserves_every_shade_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        hass = await async_start_hass(tmp_path)
        runtime = await ready_runtime()
        entry = attach_entry(hass, runtime)
        await async_mount(hass, entry, "light")
        light_id = entity_id_for(hass, "light", "display_backlight")
        requests = record_runtime_requests(monkeypatch, runtime)
        snapshot = runtime.settings_snapshot
        assert snapshot is not None

        async def show(shade_index: int, hue: float) -> tuple[float, float]:
            snapshot["backlight"] = {
                "on": True,
                "hue": hue,
                "value": 1.0,
                "shadeIndex": shade_index,
            }
            await _publish(hass, runtime)
            return tuple(_state(hass, light_id).attributes[ATTR_HS_COLOR])  # type: ignore[return-value]

        def applied() -> dict[str, Any]:
            """Return what the last request would change in the current baseline."""

            kind, changes = requests.pop()
            assert kind == "settings" and not requests
            expanded = expand_settings_changes(snapshot, validated_settings_changes(changes))
            return changed_fields(expanded, snapshot)

        try:
            # Capture and restore (a scene) every discrete state: nothing changes.
            projected = {}
            for shade_index in range(6):
                projected[shade_index] = await show(shade_index, 0.5)
                await _turn_on(hass, light_id, **{ATTR_HS_COLOR: projected[shade_index]})
                assert applied() == {}, shade_index
            assert projected[4] == (round(FIXED_SHADE_HUE, 3), 100.0)
            assert projected[5] == (180.0, 100.0)
            assert len(set(projected.values())) == 6

            # white_100 is reachable from the free color, and back.
            await show(5, 0.5)
            await _turn_on(hass, light_id, **{ATTR_HS_COLOR: projected[4]})
            white_100 = {"on": True, "hue": 0.5, "value": 1.0, "shadeIndex": 4}
            assert applied() == {"backlight": white_100}
            await show(4, 0.5)
            await _turn_on(hass, light_id, **{ATTR_HS_COLOR: (120.0, 95.0)})
            change = applied()["backlight"]
            assert change["shadeIndex"] == 5
            assert change["hue"] == pytest.approx(1 / 3)

            # A free color already showing the fixed hue keeps its own index.
            fixed_hue = FIXED_SHADE_HUE / 360.0
            free_at_fixed_hue = await show(5, fixed_hue)
            assert free_at_fixed_hue == projected[4]
            await _turn_on(hass, light_id, **{ATTR_HS_COLOR: free_at_fixed_hue})
            assert applied() == {}

            # Intermediate saturation snaps to the nearest fixed step.
            await show(5, 0.5)
            await _turn_on(hass, light_id, **{ATTR_HS_COLOR: (200.0, 60.0)})
            assert applied()["backlight"]["shadeIndex"] == 2
        finally:
            await async_stop_hass(hass, runtime)

    asyncio.run(scenario())


def test_select_ignores_boolean_indices_and_writes_white_100(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        hass = await async_start_hass(tmp_path)
        runtime = await ready_runtime()
        entry = attach_entry(hass, runtime)
        await async_mount(hass, entry, "select")
        requests = record_runtime_requests(monkeypatch, runtime)
        time_format = entity_id_for(hass, "select", "time_format")
        shade = entity_id_for(hass, "select", "display_backlight_shade")
        try:
            assert _state(hass, time_format).state == "24_hour"
            settings = runtime.settings_section("settings")
            assert settings is not None
            settings["timeFormat"] = True  # bool is an int subclass, never an index
            await _publish(hass, runtime)
            assert _state(hass, time_format).state == STATE_UNAVAILABLE

            await hass.services.async_call(
                "select",
                "select_option",
                {ATTR_ENTITY_ID: shade, "option": "white_100"},
                blocking=True,
            )
            assert requests == [("settings", {"backlight": {"shadeIndex": 4}})]
        finally:
            await async_stop_hass(hass, runtime)

    asyncio.run(scenario())


def test_night_mode_time_rejects_an_empty_interval_with_a_clear_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        hass = await async_start_hass(tmp_path)
        runtime = await ready_runtime()
        entry = attach_entry(hass, runtime)
        await async_mount(hass, entry, "time")
        start = entity_id_for(hass, "time", "night_mode_start")
        end = entity_id_for(hass, "time", "night_mode_end")
        requests = record_runtime_requests(monkeypatch, runtime)

        async def set_value(entity_id: str, value: str) -> None:
            await hass.services.async_call(
                "time", "set_value", {ATTR_ENTITY_ID: entity_id, "time": value}, blocking=True
            )

        try:
            assert _state(hass, start).state == "22:00:00"
            assert _state(hass, end).state == "06:00:00"
            for entity_id, value in ((end, "22:00:00"), (start, "06:00")):
                with pytest.raises(ServiceValidationError) as err:
                    await set_value(entity_id, value)
                assert err.value.translation_key == "night_mode_times_equal"
            assert requests == []

            await set_value(start, "23:15")
            assert requests == [("settings", {"settings": {"nightModeStart": "23:15:00"}})]
        finally:
            await async_stop_hass(hass, runtime)

    asyncio.run(scenario())


def test_unconfigured_equal_night_times_do_not_block_other_display_writes(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        hass = await async_start_hass(tmp_path)
        runtime = await ready_runtime(timeout=5.0)
        # A thermostat that never configured night mode can upload equal times.
        upload = runtime.settings_snapshot
        assert upload is not None
        upload = {**upload, "settings": {**upload["settings"]}}
        upload["settings"].update(
            {"nightModeEnabled": False, "nightModeStart": "00:00:00", "nightModeEnd": "00:00:00"}
        )
        accept_settings_snapshot(runtime, upload, received_at=datetime.now(UTC))
        await asyncio.sleep(0.002)
        now = datetime.now(UTC)
        await runtime.async_process_monitor_state(
            replace(runtime.state, last_seen=now, sample_time=now, monitor_is_sync=True)
        )
        await runtime.async_get_settings_response(requested_at=now)
        assert runtime.control_ready, runtime.control_block_reason

        entry = attach_entry(hass, runtime)
        await async_mount(hass, entry, "select")
        brightness_mode = entity_id_for(hass, "select", "display_brightness_mode")
        try:
            call = asyncio.create_task(
                hass.services.async_call(
                    "select",
                    "select_option",
                    {ATTR_ENTITY_ID: brightness_mode, "option": "adaptive"},
                    blocking=True,
                )
            )
            for _ in range(200):
                if runtime.command_status == "queued":
                    break
                await asyncio.sleep(0)
            pending = runtime._pending_command
            assert pending is not None
            desired = pending.desired["settings"]
            assert desired["brightness_mode"] == 1
            # The unrelated interval is carried through unchanged.
            assert desired["nightModeStart"] == desired["nightModeEnd"] == "00:00:00"
            response = await runtime.async_get_settings_response(requested_at=datetime.now(UTC))
            assert response["setting"]["brightness_mode"] is True

            await asyncio.sleep(0.002)
            confirmed = {**upload, "settings": {**upload["settings"], "brightness_mode": 1}}
            accept_settings_snapshot(runtime, confirmed, received_at=datetime.now(UTC))
            await call
            await hass.async_block_till_done()
            assert _state(hass, brightness_mode).state == "adaptive"
        finally:
            await async_stop_hass(hass, runtime)

    asyncio.run(scenario())


def test_baseline_capture_press_reports_persistence_failure(tmp_path: Path) -> None:
    async def scenario() -> None:
        hass = await async_start_hass(tmp_path)
        runtime = NuveRuntime(
            serial=SERIAL,
            paired=True,
            bootstrap_firmware_version="1.5.8",
            bootstrap_technician_url="https://contractor.invalid/preserved",
            bootstrap_metadata_confirmed=True,
            bootstrap_no_update_confirmed=True,
            temp_correction_version=2,
        )
        attach_memory_persistence(runtime)
        now = datetime.now(UTC)
        await runtime.async_process_monitor_state(
            NuveState(available=True, last_seen=now, sample_time=now, records_received=1)
        )
        assert runtime.can_arm_bootstrap

        async def failing_storage(candidate: dict[str, Any]) -> None:
            raise OSError("disk full")

        runtime.async_set_persistence_listener(failing_storage)
        entry = attach_entry(hass, runtime)
        entities = await async_mount(hass, entry, "button", enable_all=True)
        button_id = entity_id_for(hass, "button", "capture_settings_baseline")
        assert isinstance(entities[button_id], NuveBaselineCaptureButton)
        try:
            assert _state(hass, button_id).attributes["bootstrap_status"] is not None
            with pytest.raises(HomeAssistantError) as err:
                await hass.services.async_call(
                    "button", "press", {ATTR_ENTITY_ID: button_id}, blocking=True
                )
            assert not isinstance(err.value, ServiceValidationError)
            assert err.value.translation_key == "control_failed"
            assert runtime.bootstrap_armed_until is None
        finally:
            await async_stop_hass(hass, runtime)

    asyncio.run(scenario())
