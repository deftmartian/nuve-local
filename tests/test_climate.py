"""Tests for the Home Assistant Nuve climate entity."""

from __future__ import annotations

import asyncio
import copy
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from homeassistant.components.climate import ATTR_TEMPERATURE
from homeassistant.components.climate.const import (
    ATTR_TARGET_TEMP_HIGH,
    ATTR_TARGET_TEMP_LOW,
    HVACAction,
    HVACMode,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.nuve_local.climate import NuveClimate
from custom_components.nuve_local.models import NuveMode, NuveState
from custom_components.nuve_local.runtime import NuveRuntime
from tests.ha_harness import record_runtime_requests
from tests.helpers import (
    accept_settings_snapshot,
    ready_runtime,
    settings_upload,
)

AUTO = 3


def _f_to_c(fahrenheit: float) -> float:
    return (fahrenheit - 32.0) * 5.0 / 9.0


def _settings() -> dict[str, object]:
    return settings_upload("00-000-000000")


def test_climate_reports_confirmed_mode_and_equipment_action() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        now = datetime.now(UTC)
        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=now,
                sample_time=now,
                current_temperature=21.25,
                current_humidity=43.0,
                target_temperature=21.5,
                mode=NuveMode.HEAT,
                heating_stage=1,
                records_received=1,
            )
        )
        entity = NuveClimate(runtime)

        assert entity.hvac_mode == HVACMode.HEAT
        assert entity.hvac_action == HVACAction.HEATING
        assert entity.native_current_temperature == 21.25
        assert entity.native_target_temperature == 21.5
        assert entity.fan_mode == "auto"
        assert entity.extra_state_attributes["control_status"] == "idle"
        assert entity.extra_state_attributes["control_block_reason"] == "ready"
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_climate_does_not_infer_idle_from_mode_without_output_authority() -> None:
    runtime = NuveRuntime(serial="00-000-000000")
    entity = NuveClimate(runtime)

    runtime.state = NuveState(mode=NuveMode.COOL)
    assert entity.hvac_action is None

    runtime.state = NuveState(
        mode=NuveMode.COOL,
        cooling_stage=0,
        heating_stage=0,
        fan_active=False,
    )
    assert entity.hvac_action == HVACAction.IDLE


def test_climate_fan_mode_waits_for_post_delivery_settings_upload() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        entity = NuveClimate(runtime)
        task = asyncio.create_task(entity.async_set_fan_mode("on"))
        await asyncio.sleep(0)

        response = await runtime.async_get_settings_response(requested_at=datetime.now(UTC))
        assert response["fan"] == {"mode": 1, "workingPerHour": 30}
        baseline = _settings()
        assert response["hold_period"] == baseline["hold_period"]
        assert response["temp"] == baseline["temp"]
        assert response["mode_id"] == baseline["mode_id"]
        assert response["system"] == baseline["system"]
        assert entity.fan_mode == "auto"

        await asyncio.sleep(0.002)
        upload = _settings()
        upload["fan"] = {"mode": 1, "workingPerHour": 30}
        accept_settings_snapshot(runtime, upload, received_at=datetime.now(UTC))
        await task
        assert entity.fan_mode == "on"
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_climate_rejects_unknown_fan_mode() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        entity = NuveClimate(runtime)
        with pytest.raises(ServiceValidationError):
            await entity.async_set_fan_mode("circulate")
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_climate_projects_requested_temperature_until_confirmation() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        entity = NuveClimate(runtime)
        original = entity.native_target_temperature
        task = asyncio.create_task(entity.async_set_temperature(**{ATTR_TEMPERATURE: 22.0}))
        await asyncio.sleep(0)
        assert runtime.state.target_temperature == original
        assert entity.native_target_temperature == 22.0
        assert entity.extra_state_attributes["requested_target_temperature"] == 22.0
        assert entity.extra_state_attributes["confirmed_target_temperature"] == original
        assert entity.extra_state_attributes["control_status"] == "queued"

        response = await runtime.async_get_settings_response(requested_at=datetime.now(UTC))
        assert response["temp"] == 22.0
        assert runtime.state.target_temperature == original
        assert entity.native_target_temperature == 22.0
        assert entity.extra_state_attributes["control_status"] == "delivered"

        # At the production 30 s skew, the coherent echo plus a delivery-second
        # monitor record confirm; the echo alone keeps the request projected.
        await asyncio.sleep(0.002)
        echo = copy.deepcopy(runtime.settings_snapshot)
        assert echo is not None
        echo["temp"] = 22.0
        accept_settings_snapshot(runtime, echo, received_at=datetime.now(UTC))
        assert runtime.state.target_temperature == original
        assert entity.native_target_temperature == 22.0
        await asyncio.sleep(0.002)
        confirmed_at = datetime.now(UTC)
        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=confirmed_at,
                sample_time=confirmed_at,
                target_temperature=22.0,
                mode=NuveMode.HEAT,
                records_received=1,
            )
        )
        await task
        assert runtime.state.target_temperature == 22.0
        assert entity.native_target_temperature == 22.0
        assert entity.extra_state_attributes["control_status"] == "idle"
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_climate_requested_temperature_reverts_after_undelivered_timeout() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        runtime.command_timeout_seconds = 0.01
        entity = NuveClimate(runtime)
        confirmed = entity.native_target_temperature

        with pytest.raises(HomeAssistantError):
            task = asyncio.create_task(entity.async_set_temperature(**{ATTR_TEMPERATURE: 22.0}))
            await asyncio.sleep(0)
            assert entity.native_target_temperature == 22.0
            await task

        assert runtime.state.target_temperature == confirmed
        assert entity.native_target_temperature == confirmed
        assert entity.extra_state_attributes["control_status"] == "idle"
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_climate_rejects_out_of_range_temperature() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        entity = NuveClimate(runtime)
        assert entity.min_temp == 18.0
        assert entity.max_temp == 30.0
        with pytest.raises(ServiceValidationError):
            await entity.async_set_temperature(**{ATTR_TEMPERATURE: 17.5})
        with pytest.raises(ServiceValidationError):
            await entity.async_set_temperature(**{ATTR_TEMPERATURE: 100.0})
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_climate_exposes_only_the_active_mode_target_model() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        entity = NuveClimate(runtime)

        assert entity.native_target_temperature == 21.5
        assert entity.native_target_temperature_low is None
        assert entity.native_target_temperature_high is None

        runtime.state = replace(runtime.state, mode=NuveMode.AUTO)
        assert entity.native_target_temperature is None
        assert entity.native_target_temperature_low == 19.0
        assert entity.native_target_temperature_high == 23.0
        assert entity.min_temp == 4.0
        assert entity.max_temp == 32.0
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_unattached_fahrenheit_thermostat_exposes_its_own_grid_stops() -> None:
    async def scenario() -> None:
        # Not yet added to Home Assistant: no display unit to project into, so the
        # device's whole-Fahrenheit stops are exposed in exact canonical Celsius.
        runtime = await ready_runtime(temperature_unit=1)
        entity = NuveClimate(runtime)
        try:
            assert getattr(entity, "hass", None) is None
            assert entity.min_temp == pytest.approx(_f_to_c(65))  # 18 C is 64.4 F
            assert entity.max_temp == pytest.approx(_f_to_c(86))  # 30 C
            runtime.state = replace(runtime.state, mode=NuveMode.AUTO)
            assert entity.min_temp == pytest.approx(_f_to_c(40))  # 4 C is 39.2 F
            assert entity.max_temp == pytest.approx(_f_to_c(89))  # 32 C is 89.6 F
        finally:
            await runtime.async_shutdown()

    asyncio.run(scenario())


def test_auto_bounds_outside_auto_are_rejected_one_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        requests = record_runtime_requests(monkeypatch, runtime)
        entity = NuveClimate(runtime)
        try:
            assert entity.hvac_mode == HVACMode.HEAT
            for kwargs in (
                {ATTR_TARGET_TEMP_LOW: 19.0},
                {ATTR_TARGET_TEMP_HIGH: 24.0},
                {ATTR_TEMPERATURE: 22.0, ATTR_TARGET_TEMP_LOW: 19.0},
                {ATTR_TEMPERATURE: 22.0, ATTR_TARGET_TEMP_HIGH: 24.0},
            ):
                with pytest.raises(ServiceValidationError) as err:
                    await entity.async_set_temperature(**kwargs)
                assert err.value.translation_key == "range_requires_auto", kwargs
            assert requests == []
        finally:
            await runtime.async_shutdown()

    asyncio.run(scenario())


def test_auto_single_bound_is_bounded_by_the_kept_confirmed_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        runtime = await ready_runtime(mode_id=AUTO, auto_low=19.0, auto_high=23.0)
        requests = record_runtime_requests(monkeypatch, runtime)
        entity = NuveClimate(runtime)
        try:
            assert entity.hvac_mode == HVACMode.HEAT_COOL
            # Reaching the kept bound leaves an empty range.
            for kwargs in ({ATTR_TARGET_TEMP_LOW: 23.0}, {ATTR_TARGET_TEMP_HIGH: 19.0}):
                with pytest.raises(ServiceValidationError) as err:
                    await entity.async_set_temperature(**kwargs)
                assert err.value.translation_key == "invalid_auto_range", kwargs
            assert requests == []

            # One stop short of it sends only the moved bound.
            await entity.async_set_temperature(**{ATTR_TARGET_TEMP_LOW: 22.0})
            await entity.async_set_temperature(**{ATTR_TARGET_TEMP_HIGH: 20.0})
            assert requests == [
                ("auto", {"auto_temp_low": 22.0}),
                ("auto", {"auto_temp_high": 20.0}),
            ]
        finally:
            await runtime.async_shutdown()

    asyncio.run(scenario())


def test_heat_target_is_sent_when_no_target_is_known_yet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        runtime.state = replace(runtime.state, target_temperature=None)
        requests = record_runtime_requests(monkeypatch, runtime)
        entity = NuveClimate(runtime)
        try:
            assert entity.hvac_mode == HVACMode.HEAT
            assert entity.native_target_temperature is None
            await entity.async_set_temperature(**{ATTR_TEMPERATURE: 22.0})
            assert requests == [("settings", {"temp": 22.0})]
        finally:
            await runtime.async_shutdown()

    asyncio.run(scenario())


def test_climate_rejects_off_grid_temperature() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        entity = NuveClimate(runtime)
        assert entity.target_temperature_step == 1.0
        with pytest.raises(ServiceValidationError):
            await entity.async_set_temperature(**{ATTR_TEMPERATURE: 22.5})
        with pytest.raises(ServiceValidationError):
            await entity.async_set_temperature(**{ATTR_TEMPERATURE: 21.23})
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_emergency_heat_is_reported_read_only_and_never_aliased_to_heat() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        runtime.async_update_state(
            NuveState(
                available=True,
                last_seen=datetime.now(UTC),
                current_temperature=21.0,
                target_temperature=21.5,
                mode=NuveMode.EMERGENCY_HEAT,
                records_received=1,
            )
        )
        entity = NuveClimate(runtime)
        assert entity.hvac_mode is None
        with pytest.raises(ServiceValidationError):
            await entity.async_set_hvac_mode(HVACMode.HEAT)
        assert runtime.command_status == "idle"
        await runtime.async_shutdown()

    asyncio.run(scenario())
