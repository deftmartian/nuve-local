"""Climate control through Home Assistant's real service layer in both unit systems."""

from __future__ import annotations

import asyncio
import copy
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from homeassistant.components.climate.const import (
    ATTR_HVAC_ACTION,
    ATTR_MAX_TEMP,
    ATTR_MIN_TEMP,
    ATTR_TARGET_TEMP_HIGH,
    ATTR_TARGET_TEMP_LOW,
    ATTR_TARGET_TEMP_STEP,
    HVACAction,
    HVACMode,
)
from homeassistant.const import ATTR_ENTITY_ID, ATTR_TEMPERATURE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.util.unit_system import METRIC_SYSTEM, US_CUSTOMARY_SYSTEM, UnitSystem

from custom_components.nuve_local.climate import NuveClimate
from custom_components.nuve_local.models import NuveMode, NuveState
from custom_components.nuve_local.runtime import NuveRuntime
from tests.ha_harness import (
    async_mount,
    async_start_hass,
    async_stop_hass,
    attach_entry,
    record_runtime_requests,
)
from tests.helpers import accept_auto_mode_snapshot, accept_settings_snapshot, ready_runtime

ENTITY_ID = "climate.nuve_samo_00_000_000000"
AUTO = 3


def _f_to_c(fahrenheit: float) -> float:
    return (fahrenheit - 32.0) * 5.0 / 9.0


async def _climate(
    tmp_path: Path, units: UnitSystem, **runtime_args: Any
) -> tuple[HomeAssistant, NuveRuntime, NuveClimate]:
    hass = await async_start_hass(tmp_path, units=units)
    runtime = await ready_runtime(timeout=5.0, **runtime_args)
    entry = attach_entry(hass, runtime)
    entities = await async_mount(hass, entry, "climate")
    assert list(entities) == [ENTITY_ID]
    entity = entities[ENTITY_ID]
    assert isinstance(entity, NuveClimate)
    return hass, runtime, entity


async def _set_temperature(hass: HomeAssistant, **data: Any) -> None:
    await hass.services.async_call(
        "climate", "set_temperature", {ATTR_ENTITY_ID: ENTITY_ID, **data}, blocking=True
    )


async def _until(predicate: Callable[[], bool]) -> None:
    for _ in range(200):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition was not reached")


async def _confirm_by_monitor(runtime: NuveRuntime, **fields: Any) -> None:
    """Confirm at the production 30 s skew: delivery-second monitor, then coherent echo."""

    pending = runtime._pending_command
    assert pending is not None and pending.delivered
    await asyncio.sleep(0.002)
    now = datetime.now(UTC)
    await runtime.async_process_monitor_state(
        NuveState(available=True, last_seen=now, sample_time=now, records_received=1, **fields)
    )
    assert runtime._pending_command is pending  # not confirmable until the echo
    await asyncio.sleep(0.002)
    received_at = datetime.now(UTC)
    if pending.kind == "settings":
        upload = copy.deepcopy(runtime.settings_snapshot)
        assert upload is not None
        upload.update(copy.deepcopy(pending.desired))
        accept_settings_snapshot(runtime, upload, received_at=received_at)
    else:
        auto = copy.deepcopy(runtime.auto_mode_snapshot)
        assert auto is not None
        auto.update(copy.deepcopy(pending.desired))
        accept_auto_mode_snapshot(
            runtime, {**auto, "is_active": False, "mode": "heating"}, received_at=received_at
        )


def test_metric_service_sets_a_whole_celsius_target_end_to_end(tmp_path: Path) -> None:
    async def scenario() -> None:
        hass, runtime, _ = await _climate(tmp_path, METRIC_SYSTEM)
        try:
            state = hass.states.get(ENTITY_ID)
            assert state is not None
            assert state.state == HVACMode.HEAT
            assert state.attributes[ATTR_MIN_TEMP] == 18.0
            assert state.attributes[ATTR_MAX_TEMP] == 30.0
            assert state.attributes[ATTR_TARGET_TEMP_STEP] == 1.0
            assert state.attributes[ATTR_TEMPERATURE] == 21.5

            call = asyncio.create_task(_set_temperature(hass, **{ATTR_TEMPERATURE: 22}))
            await _until(lambda: runtime.command_status == "queued")
            response = await runtime.async_get_settings_response(requested_at=datetime.now(UTC))
            assert response["temp"] == 22.0
            await _confirm_by_monitor(runtime, target_temperature=22.0, mode=NuveMode.HEAT)
            await call
            await hass.async_block_till_done()
            state = hass.states.get(ENTITY_ID)
            assert state is not None and state.attributes[ATTR_TEMPERATURE] == 22.0
        finally:
            await async_stop_hass(hass, runtime)

    asyncio.run(scenario())


def test_metric_service_keeps_whole_celsius_semantics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        hass, runtime, _ = await _climate(tmp_path, METRIC_SYSTEM)
        requests = record_runtime_requests(monkeypatch, runtime)
        try:
            for celsius in range(18, 31):
                await _set_temperature(hass, **{ATTR_TEMPERATURE: celsius})
            assert requests == [("settings", {"temp": float(celsius)}) for celsius in range(18, 31)]
            requests.clear()

            # A Fahrenheit-grid value is not a Celsius slider stop on a metric instance.
            for value in (22.5, _f_to_c(72)):
                with pytest.raises(ServiceValidationError) as err:
                    await _set_temperature(hass, **{ATTR_TEMPERATURE: value})
                assert err.value.translation_key == "invalid_temperature"
            # Home Assistant's own range check rejects values outside min/max.
            for value in (17, 31):
                with pytest.raises(ServiceValidationError) as err:
                    await _set_temperature(hass, **{ATTR_TEMPERATURE: value})
                assert err.value.translation_key == "temp_out_of_range"
            # Re-submitting the displayed device value is a no-op, never an error.
            await _set_temperature(hass, **{ATTR_TEMPERATURE: 21.5})
            assert requests == []
        finally:
            await async_stop_hass(hass, runtime)

    asyncio.run(scenario())


def test_fahrenheit_service_sets_a_whole_fahrenheit_target_end_to_end(tmp_path: Path) -> None:
    async def scenario() -> None:
        hass, runtime, _ = await _climate(tmp_path, US_CUSTOMARY_SYSTEM, temperature_unit=1)
        try:
            state = hass.states.get(ENTITY_ID)
            assert state is not None
            # 18 C is 64.4 F: the slider starts at the first whole-Fahrenheit stop
            # inside the firmware range, never at a rounded-down 64 F.
            assert state.attributes[ATTR_MIN_TEMP] == 65
            assert state.attributes[ATTR_MAX_TEMP] == 86
            assert state.attributes[ATTR_TEMPERATURE] == 71  # 21.5 C
            assert state.attributes[ATTR_TARGET_TEMP_STEP] == 1.0

            call = asyncio.create_task(_set_temperature(hass, **{ATTR_TEMPERATURE: 74}))
            await _until(lambda: runtime.command_status == "queued")
            response = await runtime.async_get_settings_response(requested_at=datetime.now(UTC))
            # The exact canonical conversion the firmware itself writes for 74 F.
            assert response["temp"] == _f_to_c(74)
            await _confirm_by_monitor(runtime, target_temperature=_f_to_c(74), mode=NuveMode.HEAT)
            await call
            await hass.async_block_till_done()
            state = hass.states.get(ENTITY_ID)
            assert state is not None and state.attributes[ATTR_TEMPERATURE] == 74
        finally:
            await async_stop_hass(hass, runtime)

    asyncio.run(scenario())


def test_fahrenheit_service_accepts_every_displayed_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        hass, runtime, _ = await _climate(tmp_path, US_CUSTOMARY_SYSTEM, temperature_unit=1)
        requests = record_runtime_requests(monkeypatch, runtime)
        try:
            stops = [stop for stop in range(65, 87) if stop != 71]  # 71 F is displayed now
            for stop in stops:
                await _set_temperature(hass, **{ATTR_TEMPERATURE: stop})
            assert requests == [("settings", {"temp": _f_to_c(stop)}) for stop in stops]
            requests.clear()

            await _set_temperature(hass, **{ATTR_TEMPERATURE: 71})
            assert requests == []
            for value in (64, 87):
                with pytest.raises(ServiceValidationError) as err:
                    await _set_temperature(hass, **{ATTR_TEMPERATURE: value})
                assert err.value.translation_key == "temp_out_of_range"
            with pytest.raises(ServiceValidationError) as err:
                await _set_temperature(hass, **{ATTR_TEMPERATURE: 72.5})
            assert err.value.translation_key == "invalid_temperature"
            assert requests == []
        finally:
            await async_stop_hass(hass, runtime)

    asyncio.run(scenario())


def test_us_customary_celsius_thermostat_stays_on_whole_celsius_end_to_end(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        # The thermostat itself displays Celsius (temperatureUnit 0); only Home
        # Assistant shows Fahrenheit. Wire setpoints stay whole Celsius.
        hass, runtime, _ = await _climate(tmp_path, US_CUSTOMARY_SYSTEM, temperature_unit=0)
        try:
            state = hass.states.get(ENTITY_ID)
            assert state is not None
            assert state.attributes[ATTR_TARGET_TEMP_STEP] == 1.8  # one whole Celsius
            assert state.attributes[ATTR_MIN_TEMP] == 64  # 18 C shown as 64 F
            assert state.attributes[ATTR_MAX_TEMP] == 86  # 30 C
            assert state.attributes[ATTR_TEMPERATURE] == 71  # 21.5 C

            call = asyncio.create_task(_set_temperature(hass, **{ATTR_TEMPERATURE: 72}))
            await _until(lambda: runtime.command_status == "queued")
            response = await runtime.async_get_settings_response(requested_at=datetime.now(UTC))
            assert response["temp"] == 22.0  # 72 F is 22.2 C: the nearest whole-Celsius stop
            await _confirm_by_monitor(runtime, target_temperature=22.0, mode=NuveMode.HEAT)
            await call
            await hass.async_block_till_done()
            state = hass.states.get(ENTITY_ID)
            assert state is not None and state.attributes[ATTR_TEMPERATURE] == 72  # 71.6 F
        finally:
            await async_stop_hass(hass, runtime)

    asyncio.run(scenario())


def test_us_customary_celsius_thermostat_steps_one_celsius_stop_per_press(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        hass, runtime, _ = await _climate(tmp_path, US_CUSTOMARY_SYSTEM, temperature_unit=0)
        requests = record_runtime_requests(monkeypatch, runtime)
        try:
            # The frontend adds the 1.8 F step to the rounded, displayed stop.
            for celsius in range(18, 30):
                shown = round(celsius * 9 / 5 + 32)
                await _set_temperature(hass, **{ATTR_TEMPERATURE: shown + 1.8})
            # ...and every whole Fahrenheit value in range maps to whole Celsius.
            for fahrenheit in range(64, 87):
                if fahrenheit != 71:  # 71 F is the displayed 21.5 C
                    await _set_temperature(hass, **{ATTR_TEMPERATURE: fahrenheit})
            stepped = [changes["temp"] for _, changes in requests[:12]]
            assert stepped == [float(celsius + 1) for celsius in range(18, 30)]
            assert all(
                kind == "settings" and float(changes["temp"]).is_integer()
                for kind, changes in requests
            )
            assert {changes["temp"] for _, changes in requests[12:]} == {
                float(celsius) for celsius in range(18, 31)
            }
            for value in (63, 87):
                with pytest.raises(ServiceValidationError) as err:
                    await _set_temperature(hass, **{ATTR_TEMPERATURE: value})
                assert err.value.translation_key == "temp_out_of_range"
        finally:
            await async_stop_hass(hass, runtime)

    asyncio.run(scenario())


def test_metric_fahrenheit_thermostat_uses_the_device_fahrenheit_grid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        hass, runtime, _ = await _climate(tmp_path, METRIC_SYSTEM, temperature_unit=1)
        requests = record_runtime_requests(monkeypatch, runtime)
        try:
            state = hass.states.get(ENTITY_ID)
            assert state is not None
            assert state.attributes[ATTR_MIN_TEMP] == 18.3  # 65 F
            assert state.attributes[ATTR_MAX_TEMP] == 30.0  # 86 F
            await _set_temperature(hass, **{ATTR_TEMPERATURE: 22})
            await _set_temperature(hass, **{ATTR_TEMPERATURE: 22.8})
            assert requests == [
                ("settings", {"temp": _f_to_c(72)}),  # 22 C is 71.6 F
                ("settings", {"temp": _f_to_c(73)}),
            ]
        finally:
            await async_stop_hass(hass, runtime)

    asyncio.run(scenario())


def test_metric_fahrenheit_thermostat_steps_and_ranges_auto_on_the_device_grid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        hass, runtime, _ = await _climate(tmp_path, METRIC_SYSTEM, mode_id=AUTO, temperature_unit=1)
        requests = record_runtime_requests(monkeypatch, runtime)
        try:
            state = hass.states.get(ENTITY_ID)
            assert state is not None and state.state == HVACMode.HEAT_COOL
            # One whole-Fahrenheit device stop, shown in Celsius.
            assert state.attributes[ATTR_TARGET_TEMP_STEP] == 0.56
            assert state.attributes[ATTR_MIN_TEMP] == 4.4  # 40 F, first stop >= 4 C
            assert state.attributes[ATTR_MAX_TEMP] == 31.7  # 89 F, last stop <= 32 C
            assert state.attributes[ATTR_TARGET_TEMP_LOW] == 19.0
            assert state.attributes[ATTR_TARGET_TEMP_HIGH] == 23.0
            assert state.attributes[ATTR_TEMPERATURE] is None

            # One 0.56 press from the displayed low lands on the next device stop;
            # the untouched high keeps its exact device value.
            await _set_temperature(
                hass, **{ATTR_TARGET_TEMP_LOW: 19.56, ATTR_TARGET_TEMP_HIGH: 23.0}
            )
            # Arbitrary Celsius input snaps to the nearest in-range Fahrenheit stop.
            await _set_temperature(
                hass, **{ATTR_TARGET_TEMP_LOW: 20.3, ATTR_TARGET_TEMP_HIGH: 23.0}
            )
            # The displayed range ends are themselves valid device stops.
            await _set_temperature(hass, **{ATTR_TARGET_TEMP_LOW: 4.4, ATTR_TARGET_TEMP_HIGH: 31.7})
            assert requests == [
                ("auto", {"auto_temp_low": _f_to_c(67)}),  # 19.56 C is 67.2 F
                ("auto", {"auto_temp_low": _f_to_c(69)}),  # 20.3 C is 68.5 F
                ("auto", {"auto_temp_low": _f_to_c(40), "auto_temp_high": _f_to_c(89)}),
            ]
        finally:
            await async_stop_hass(hass, runtime)

    asyncio.run(scenario())


def test_displayed_auto_range_is_not_a_silent_success_while_control_is_blocked(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        hass, runtime, _ = await _climate(tmp_path, METRIC_SYSTEM, mode_id=AUTO)
        displayed = {ATTR_TARGET_TEMP_LOW: 19, ATTR_TARGET_TEMP_HIGH: 23}
        try:
            # Ready: re-submitting both displayed bounds is a quiet no-op.
            await _set_temperature(hass, **displayed)
            assert runtime.command_status == "idle"

            call = asyncio.create_task(
                _set_temperature(hass, **{ATTR_TARGET_TEMP_LOW: 20, ATTR_TARGET_TEMP_HIGH: 23})
            )
            await _until(lambda: runtime.command_status == "queued")
            # Nothing to send, but the in-flight Auto request must still surface.
            with pytest.raises(ServiceValidationError) as err:
                await _set_temperature(hass, **displayed)
            assert err.value.translation_key == "control_busy"
            runtime._complete_pending("not_ready")
            with pytest.raises(ServiceValidationError):
                await call

            runtime.state = replace(runtime.state, schedule_type=2)
            with pytest.raises(ServiceValidationError) as err:
                await _set_temperature(hass, **displayed)
            assert err.value.translation_key == "control_not_ready"

            runtime.state = replace(runtime.state, schedule_type=9)
            runtime.control_enabled = False
            with pytest.raises(ServiceValidationError) as err:
                await _set_temperature(hass, **displayed)
            assert err.value.translation_key == "control_disabled"
            assert runtime.command_status == "idle"
        finally:
            await async_stop_hass(hass, runtime)

    asyncio.run(scenario())


def test_displayed_value_is_not_a_silent_success_while_control_is_blocked(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        hass, runtime, _ = await _climate(tmp_path, METRIC_SYSTEM)
        try:
            # Ready: re-submitting the displayed value is a quiet no-op.
            await _set_temperature(hass, **{ATTR_TEMPERATURE: 21.5})
            assert runtime.command_status == "idle"

            call = asyncio.create_task(_set_temperature(hass, **{ATTR_TEMPERATURE: 22}))
            await _until(lambda: runtime.command_status == "queued")
            # The in-flight request is displayed; repeating it must not succeed.
            with pytest.raises(ServiceValidationError) as err:
                await _set_temperature(hass, **{ATTR_TEMPERATURE: 22})
            assert err.value.translation_key == "control_busy"
            runtime._complete_pending("not_ready")
            with pytest.raises(ServiceValidationError):
                await call

            runtime.state = replace(runtime.state, schedule_type=2)
            with pytest.raises(ServiceValidationError) as err:
                await _set_temperature(hass, **{ATTR_TEMPERATURE: 21.5})
            assert err.value.translation_key == "control_not_ready"

            runtime.state = replace(runtime.state, schedule_type=9)
            runtime.control_enabled = False
            with pytest.raises(ServiceValidationError) as err:
                await _set_temperature(hass, **{ATTR_TEMPERATURE: 21.5})
            assert err.value.translation_key == "control_disabled"
        finally:
            await async_stop_hass(hass, runtime)

    asyncio.run(scenario())


def test_fahrenheit_auto_range_changes_only_the_moved_bound_end_to_end(tmp_path: Path) -> None:
    async def scenario() -> None:
        hass, runtime, _ = await _climate(
            tmp_path, US_CUSTOMARY_SYSTEM, mode_id=AUTO, temperature_unit=1
        )
        try:
            state = hass.states.get(ENTITY_ID)
            assert state is not None and state.state == HVACMode.HEAT_COOL
            assert state.attributes[ATTR_MIN_TEMP] == 40  # 4 C = 39.2 F
            assert state.attributes[ATTR_MAX_TEMP] == 89  # 32 C = 89.6 F
            assert state.attributes[ATTR_TARGET_TEMP_LOW] == 66  # 19 C
            assert state.attributes[ATTR_TARGET_TEMP_HIGH] == 73  # 23 C = 73.4 F
            assert state.attributes[ATTR_TEMPERATURE] is None

            # The frontend submits both bounds, the untouched one rounded for display.
            call = asyncio.create_task(
                _set_temperature(hass, **{ATTR_TARGET_TEMP_LOW: 67, ATTR_TARGET_TEMP_HIGH: 73})
            )
            await _until(lambda: runtime.command_status == "queued")
            pending = runtime._pending_command
            assert pending is not None and pending.desired == {"auto_temp_low": _f_to_c(67)}
            response = await runtime.async_get_auto_mode_response(requested_at=datetime.now(UTC))
            assert response["auto_temp_low"] == _f_to_c(67)
            # The untouched bound keeps its exact value instead of becoming 73 F.
            assert response["auto_temp_high"] == 23.0
            await _confirm_by_monitor(
                runtime, auto_temperature_low=_f_to_c(67), auto_temperature_high=23.0
            )
            await call
            await hass.async_block_till_done()
            state = hass.states.get(ENTITY_ID)
            assert state is not None
            assert state.attributes[ATTR_TARGET_TEMP_LOW] == 67
            assert state.attributes[ATTR_TARGET_TEMP_HIGH] == 73
        finally:
            await async_stop_hass(hass, runtime)

    asyncio.run(scenario())


def test_fahrenheit_auto_range_accepts_every_displayed_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        hass, runtime, _ = await _climate(
            tmp_path,
            US_CUSTOMARY_SYSTEM,
            mode_id=AUTO,
            auto_low=4.0,
            auto_high=32.0,
            temperature_unit=1,
        )
        requests = record_runtime_requests(monkeypatch, runtime)
        try:
            state = hass.states.get(ENTITY_ID)
            assert state is not None
            assert state.attributes[ATTR_TARGET_TEMP_LOW] == 39  # 39.2 F, device-originated
            assert state.attributes[ATTR_TARGET_TEMP_HIGH] == 90  # 89.6 F, device-originated
            for stop in range(40, 89):
                await _set_temperature(
                    hass, **{ATTR_TARGET_TEMP_LOW: stop, ATTR_TARGET_TEMP_HIGH: 89}
                )
            assert requests == [
                ("auto", {"auto_temp_low": _f_to_c(stop), "auto_temp_high": _f_to_c(89)})
                for stop in range(40, 89)
            ]
        finally:
            await async_stop_hass(hass, runtime)

    asyncio.run(scenario())


def test_fahrenheit_auto_single_bound_keeps_a_device_fahrenheit_float(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        # A thermostat displaying Fahrenheit uploads 67 F / 74 F as repeating decimals.
        hass, runtime, entity = await _climate(
            tmp_path,
            US_CUSTOMARY_SYSTEM,
            mode_id=AUTO,
            auto_low=_f_to_c(67),
            auto_high=_f_to_c(74),
            temperature_unit=1,
        )
        requests = record_runtime_requests(monkeypatch, runtime)
        try:
            await entity.async_set_temperature(**{ATTR_TARGET_TEMP_HIGH: _f_to_c(76)})
            await entity.async_set_temperature(**{ATTR_TARGET_TEMP_LOW: _f_to_c(65)})
            assert requests == [
                ("auto", {"auto_temp_high": _f_to_c(76)}),
                ("auto", {"auto_temp_low": _f_to_c(65)}),
            ]
        finally:
            await async_stop_hass(hass, runtime)

    asyncio.run(scenario())


def test_metric_auto_range_keeps_a_device_fahrenheit_float(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        hass, runtime, _ = await _climate(
            tmp_path, METRIC_SYSTEM, mode_id=AUTO, auto_low=_f_to_c(67), auto_high=_f_to_c(74)
        )
        requests = record_runtime_requests(monkeypatch, runtime)
        try:
            state = hass.states.get(ENTITY_ID)
            assert state is not None
            assert state.attributes[ATTR_TARGET_TEMP_LOW] == 19.4
            assert state.attributes[ATTR_TARGET_TEMP_HIGH] == 23.3
            # Moving only the low bound: the displayed 23.3 C high is not a Celsius
            # stop, but it is the device's own value and is kept exactly.
            await _set_temperature(hass, **{ATTR_TARGET_TEMP_LOW: 20, ATTR_TARGET_TEMP_HIGH: 23.3})
            assert requests == [("auto", {"auto_temp_low": 20.0})]
            requests.clear()

            with pytest.raises(ServiceValidationError) as err:
                await _set_temperature(
                    hass, **{ATTR_TARGET_TEMP_LOW: 20.5, ATTR_TARGET_TEMP_HIGH: 23.3}
                )
            assert err.value.translation_key == "invalid_auto_temperature"
            # Unchanged as displayed on both bounds: nothing to send.
            await _set_temperature(
                hass, **{ATTR_TARGET_TEMP_LOW: 19.4, ATTR_TARGET_TEMP_HIGH: 23.3}
            )
            assert requests == []
        finally:
            await async_stop_hass(hass, runtime)

    asyncio.run(scenario())


def test_climate_service_rejections_are_translated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        hass, runtime, entity = await _climate(tmp_path, METRIC_SYSTEM)
        requests = record_runtime_requests(monkeypatch, runtime)

        async def rejected(key: str, operation: Awaitable[Any]) -> None:
            with pytest.raises(ServiceValidationError) as err:
                await operation
            assert err.value.translation_key == key

        try:
            await rejected(
                "combined_change_unsupported",
                _set_temperature(hass, **{ATTR_TEMPERATURE: 22, "hvac_mode": HVACMode.COOL}),
            )
            await rejected(
                "range_requires_auto",
                _set_temperature(hass, **{ATTR_TARGET_TEMP_LOW: 19, ATTR_TARGET_TEMP_HIGH: 24}),
            )
            # The service schema always supplies a temperature; a direct call need not.
            await rejected("temperature_required", entity.async_set_temperature(hvac_mode="heat"))
            for mode in ("dry", "not-a-mode"):
                await rejected("unsupported_hvac_mode", entity.async_set_hvac_mode(mode))  # type: ignore[arg-type]
            await rejected("unsupported_fan_mode", entity.async_set_fan_mode("circulate"))

            snapshot = runtime.settings_snapshot
            assert snapshot is not None
            snapshot["fan"] = {"mode": 0}
            await rejected("control_not_ready", entity.async_set_fan_mode("on"))

            runtime.state = replace(runtime.state, mode=NuveMode.AUTO)
            await rejected(
                "invalid_auto_temperature", entity.async_set_temperature(**{ATTR_TEMPERATURE: 22})
            )
            await rejected(
                "invalid_auto_range",
                _set_temperature(hass, **{ATTR_TARGET_TEMP_LOW: 21, ATTR_TARGET_TEMP_HIGH: 21}),
            )
            await rejected(
                "invalid_auto_temperature",
                _set_temperature(hass, **{ATTR_TARGET_TEMP_LOW: 20.5, ATTR_TARGET_TEMP_HIGH: 24}),
            )
            runtime.state = replace(runtime.state, auto_temperature_low=None)
            await rejected(
                "auto_baseline_missing",
                entity.async_set_temperature(**{ATTR_TARGET_TEMP_HIGH: 24}),
            )
            assert requests == []

            # Mode and fan changes reach the runtime unchanged.
            runtime.state = replace(runtime.state, mode=NuveMode.HEAT)
            await hass.services.async_call(
                "climate",
                "set_hvac_mode",
                {ATTR_ENTITY_ID: ENTITY_ID, "hvac_mode": HVACMode.COOL},
                blocking=True,
            )
            assert requests == [("settings", {"mode_id": int(NuveMode.COOL)})]
        finally:
            await async_stop_hass(hass, runtime)

    asyncio.run(scenario())


def test_control_failures_surface_as_home_assistant_errors(tmp_path: Path) -> None:
    async def scenario() -> None:
        hass, runtime, _ = await _climate(tmp_path, METRIC_SYSTEM)
        runtime.command_timeout_seconds = 0.01
        try:
            with pytest.raises(HomeAssistantError) as err:
                await _set_temperature(hass, **{ATTR_TEMPERATURE: 23})
            assert err.value.translation_key == "command_timeout"
        finally:
            await async_stop_hass(hass, runtime)

    asyncio.run(scenario())


def test_climate_state_reports_humidity_and_every_action(tmp_path: Path) -> None:
    async def scenario() -> None:
        hass, runtime, _ = await _climate(tmp_path, METRIC_SYSTEM)
        base = runtime.state
        try:
            cases = (
                (replace(base, cooling_stage=1, current_humidity=48.5), HVACAction.COOLING),
                (replace(base, heating_stage=2), HVACAction.HEATING),
                (replace(base, mode=NuveMode.OFF, cooling_stage=0, heating_stage=0), "off"),
                (replace(base, cooling_stage=0, heating_stage=0, fan_active=True), "fan"),
                (
                    replace(base, cooling_stage=0, heating_stage=0, fan_active=False),
                    HVACAction.IDLE,
                ),
                (replace(base, cooling_stage=None, heating_stage=None, fan_active=None), None),
            )
            for state, action in cases:
                runtime.state = state
                runtime._notify_listeners()
                await hass.async_block_till_done()
                ha_state = hass.states.get(ENTITY_ID)
                assert ha_state is not None
                assert ha_state.attributes.get(ATTR_HVAC_ACTION) == action
            runtime.state = replace(base, current_humidity=48.5)
            runtime._notify_listeners()
            await hass.async_block_till_done()
            ha_state = hass.states.get(ENTITY_ID)
            assert ha_state is not None
            assert ha_state.attributes["current_humidity"] == 48.5
            assert ha_state.attributes["control_block_reason"] == "ready"
        finally:
            await async_stop_hass(hass, runtime)

    asyncio.run(scenario())
