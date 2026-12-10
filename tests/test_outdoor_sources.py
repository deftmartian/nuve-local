"""Outdoor source selection: freshness, fallback, and the periodic re-check."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.util import dt as dt_util

from custom_components.nuve_local.const import (
    MAX_OUTDOOR_TEMPERATURE,
    MIN_OUTDOOR_TEMPERATURE,
    OUTDOOR_MAX_AGE_SECONDS,
)
from custom_components.nuve_local.runtime import NuveRuntime
from custom_components.nuve_local.sources import (
    ForecastRefresh,
    register_outdoor_updates,
    validated_outdoor_temperature_c,
)
from tests.ha_harness import async_start_hass, async_stop_hass

SENSOR = "sensor.outdoor"
WEATHER = "weather.local"
FRESH = timedelta(minutes=1)
STALE = timedelta(seconds=OUTDOOR_MAX_AGE_SECONDS + 60)


@dataclass
class FakeState:
    state: str
    attributes: dict[str, Any]
    name: str
    last_reported: datetime


@dataclass
class FakeStates:
    states: dict[str, FakeState] = field(default_factory=dict)

    def get(self, entity_id: str) -> FakeState | None:
        return self.states.get(entity_id)


@dataclass
class FakeHass:
    states: FakeStates = field(default_factory=FakeStates)


def _sensor(celsius: float, age: timedelta) -> FakeState:
    return FakeState(
        state=str(celsius),
        attributes={"unit_of_measurement": "°C"},
        name="Outdoor sensor",
        last_reported=datetime.now(UTC) - age,
    )


def _weather(celsius: float, age: timedelta) -> FakeState:
    return FakeState(
        state="cloudy",
        attributes={"temperature": celsius, "temperature_unit": "°C", "humidity": 80},
        name="Local Forecast",
        last_reported=datetime.now(UTC) - age,
    )


@dataclass
class Harness:
    hass: FakeHass
    runtime: NuveRuntime
    recheck: Any
    notifications: list[None]


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> Any:
    def build(
        *, sensor: FakeState | None, weather: FakeState | None, weather_configured: bool = False
    ) -> Harness:
        hass = FakeHass()
        if sensor is not None:
            hass.states.states[SENSOR] = sensor
        if weather is not None:
            hass.states.states[WEATHER] = weather
        runtime = NuveRuntime(serial="00-000-000000")
        notifications: list[None] = []
        runtime.async_subscribe(lambda: notifications.append(None))
        intervals: list[Any] = []
        monkeypatch.setattr(
            "custom_components.nuve_local.sources.async_track_state_change_event",
            lambda *args, **kwargs: lambda: None,
        )
        monkeypatch.setattr(
            "custom_components.nuve_local.sources.async_track_state_report_event",
            lambda *args, **kwargs: lambda: None,
        )

        def track_interval(hass: Any, action: Any, interval: timedelta, **kwargs: Any) -> Any:
            intervals.append((action, interval))
            return lambda: None

        monkeypatch.setattr(
            "custom_components.nuve_local.sources.async_track_time_interval", track_interval
        )
        unsubs = register_outdoor_updates(
            hass,  # type: ignore[arg-type]
            runtime,
            outdoor_entity_id=SENSOR if sensor is not None else None,
            weather_entity_id=WEATHER if weather is not None or weather_configured else None,
        )
        assert len(unsubs) == 3
        [(recheck, interval)] = intervals
        assert interval == timedelta(seconds=60)
        return Harness(hass, runtime, recheck, notifications)

    return build


def test_a_fresh_override_sensor_wins(harness: Any) -> None:
    h = harness(sensor=_sensor(4.0, FRESH), weather=_weather(9.0, FRESH))

    assert h.runtime.outdoor_sources_configured is True
    assert h.runtime.outdoor_source == "override_sensor"
    assert h.runtime.outdoor_temperature_c == pytest.approx(4.0)
    assert h.runtime.outdoor_is_fresh is True


def test_a_quiet_override_sensor_falls_back_to_a_fresh_weather_entity(harness: Any) -> None:
    h = harness(sensor=_sensor(4.0, STALE), weather=_weather(9.0, FRESH))

    assert h.runtime.outdoor_source == "weather_entity"
    assert h.runtime.outdoor_temperature_c == pytest.approx(9.0)
    assert h.runtime.outdoor_is_fresh is True


def test_when_nothing_is_fresh_the_preferred_source_is_kept_and_reported_stale(
    harness: Any,
) -> None:
    h = harness(sensor=_sensor(4.0, STALE), weather=_weather(9.0, STALE))

    assert h.runtime.outdoor_source == "override_sensor"
    assert h.runtime.outdoor_temperature_c == pytest.approx(4.0)
    assert h.runtime.outdoor_is_fresh is False


def test_the_recheck_switches_source_when_the_override_goes_quiet(harness: Any) -> None:
    h = harness(sensor=_sensor(4.0, FRESH), weather=_weather(9.0, FRESH))
    assert h.runtime.outdoor_source == "override_sensor"

    # No state event: the sensor simply stops reporting.
    h.hass.states.states[SENSOR].last_reported = datetime.now(UTC) - STALE
    before = len(h.notifications)
    h.recheck(None)

    assert h.runtime.outdoor_source == "weather_entity"
    assert h.runtime.outdoor_is_fresh is True
    assert len(h.notifications) == before + 1


def test_the_recheck_publishes_expiry_once_and_is_otherwise_quiet(harness: Any) -> None:
    h = harness(sensor=_sensor(4.0, FRESH), weather=None)

    # Nothing changed: no notification, so entities are not rewritten every minute.
    before = len(h.notifications)
    h.recheck(None)
    assert len(h.notifications) == before

    # The only source ages past the limit: publish the change to stale once.
    h.hass.states.states[SENSOR].last_reported = datetime.now(UTC) - STALE
    h.recheck(None)
    assert h.runtime.outdoor_is_fresh is False
    assert len(h.notifications) == before + 1

    h.recheck(None)
    assert len(h.notifications) == before + 1

    # The sensor reports again (seen here by the recheck): fresh is published.
    h.hass.states.states[SENSOR].last_reported = datetime.now(UTC)
    h.recheck(None)
    assert h.runtime.outdoor_is_fresh is True
    assert len(h.notifications) == before + 2


def test_unusable_sources_still_project_unavailable(harness: Any) -> None:
    sensor = _sensor(4.0, FRESH)
    sensor.state = "unavailable"
    h = harness(sensor=sensor, weather=None)

    assert h.runtime.outdoor_temperature_c is None
    assert h.runtime.outdoor_is_fresh is False


def test_a_fresh_override_borrows_humidity_and_conditions_from_fresh_weather(
    harness: Any,
) -> None:
    h = harness(sensor=_sensor(4.0, FRESH), weather=_weather(9.0, FRESH))

    assert h.runtime.outdoor_source == "override_sensor"
    assert h.runtime.outdoor_humidity_percent == 80.0
    assert h.runtime.outdoor_weather == {"icon": "04d", "description": "cloudy"}
    assert h.runtime.outdoor_location_name == "Local"


@pytest.mark.parametrize("weather_state", ["stale", "unavailable", "unknown"])
def test_a_fresh_override_never_borrows_from_stale_or_unusable_weather(
    harness: Any, weather_state: str
) -> None:
    weather = _weather(9.0, STALE if weather_state == "stale" else FRESH)
    if weather_state != "stale":
        weather.state = weather_state
    h = harness(sensor=_sensor(4.0, FRESH), weather=weather)

    assert h.runtime.outdoor_source == "override_sensor"
    assert h.runtime.outdoor_is_fresh is True
    assert h.runtime.outdoor_temperature_c == pytest.approx(4.0)
    # Old humidity and conditions must not ride along with a current temperature.
    assert h.runtime.outdoor_humidity_percent is None
    assert h.runtime.outdoor_weather is None


def test_the_override_keeps_its_own_humidity_when_weather_is_stale(harness: Any) -> None:
    sensor = _sensor(4.0, FRESH)
    sensor.attributes["humidity"] = 65
    h = harness(sensor=sensor, weather=_weather(9.0, STALE))

    assert h.runtime.outdoor_humidity_percent == 65.0
    assert h.runtime.outdoor_weather is None


def test_stale_weather_as_the_only_source_keeps_its_own_conditions(harness: Any) -> None:
    h = harness(sensor=None, weather=_weather(9.0, STALE))

    assert h.runtime.outdoor_source == "weather_entity"
    assert h.runtime.outdoor_is_fresh is False
    assert h.runtime.outdoor_humidity_percent == 80.0
    assert h.runtime.outdoor_weather == {"icon": "04d", "description": "cloudy"}


def test_a_configured_weather_entity_without_a_state_is_skipped(harness: Any) -> None:
    h = harness(sensor=_sensor(4.0, FRESH), weather=None, weather_configured=True)

    assert h.runtime.outdoor_source == "override_sensor"
    assert h.runtime.outdoor_temperature_c == pytest.approx(4.0)
    assert h.runtime.outdoor_is_fresh is True
    # Nothing to borrow: the sensor keeps its own name and has no conditions.
    assert h.runtime.outdoor_location_name == "Outdoor sensor"
    assert h.runtime.outdoor_humidity_percent is None
    assert h.runtime.outdoor_weather is None

    alone = harness(sensor=None, weather=None, weather_configured=True)
    assert alone.runtime.outdoor_temperature_c is None
    assert alone.runtime.outdoor_is_fresh is False


@pytest.mark.parametrize("unit", [None, "", 1])
def test_outdoor_temperature_without_a_unit_string_is_rejected(unit: Any) -> None:
    with pytest.raises(ValueError, match="missing its unit"):
        validated_outdoor_temperature_c(10.0, unit)


def test_outdoor_temperature_range_is_inclusive_and_finite() -> None:
    celsius = UnitOfTemperature.CELSIUS
    fahrenheit = UnitOfTemperature.FAHRENHEIT
    for bound in (MIN_OUTDOOR_TEMPERATURE, MAX_OUTDOOR_TEMPERATURE):
        assert validated_outdoor_temperature_c(bound, celsius) == bound
    assert validated_outdoor_temperature_c(50.0, fahrenheit) == pytest.approx(10.0)
    for value in (
        MIN_OUTDOOR_TEMPERATURE - 0.01,
        MAX_OUTDOOR_TEMPERATURE + 0.01,
        float("nan"),
        float("inf"),
        float("-inf"),
    ):
        with pytest.raises(ValueError, match="outside the validated range"):
            validated_outdoor_temperature_c(value, celsius)


def _tomorrow_rows() -> list[dict[str, Any]]:
    tomorrow = dt_util.now().date() + timedelta(days=1)
    return [
        {
            "datetime": tomorrow.isoformat(),
            "temperature": 18.0,
            "templow": 9.0,
            "condition": "sunny",
        }
    ]


def _register_forecasts(
    hass: HomeAssistant, calls: list[None], release: asyncio.Event | None = None
) -> None:
    async def get_forecasts(call: ServiceCall) -> ServiceResponse:
        calls.append(None)
        if release is not None:
            await release.wait()
        return {WEATHER: {"forecast": _tomorrow_rows()}}

    hass.services.async_register(
        "weather", "get_forecasts", get_forecasts, supports_response=SupportsResponse.ONLY
    )


async def _until(predicate: Any) -> None:
    for _ in range(200):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition was not reached")


def test_forecast_refresh_reports_a_missing_or_unusable_source_without_calling_it(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        hass = await async_start_hass(tmp_path)
        calls: list[None] = []
        _register_forecasts(hass, calls)
        runtime = NuveRuntime(serial="00-000-000000")
        refresh = ForecastRefresh(hass, runtime, weather_entity_id=WEATHER)
        attributes = {"temperature_unit": "°C"}
        try:
            for unusable in (None, "unavailable", "unknown"):
                hass.states.async_set(WEATHER, "cloudy", attributes)
                await refresh.async_refresh()
                assert runtime.forecast_status == "ok"
                served = len(calls)

                if unusable is None:
                    hass.states.async_remove(WEATHER)
                else:
                    hass.states.async_set(WEATHER, unusable, attributes)
                await refresh.async_refresh()
                assert runtime.forecast_status == "source_unavailable", unusable
                assert len(calls) == served, unusable
            assert len(calls) == 3
        finally:
            await refresh.async_close()
            await async_stop_hass(hass, runtime)

    asyncio.run(scenario())


def test_forecast_city_is_the_trimmed_location_or_else_the_raw_source_name(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        hass = await async_start_hass(tmp_path)
        calls: list[None] = []
        _register_forecasts(hass, calls)
        runtime = NuveRuntime(serial="00-000-000000")
        refresh = ForecastRefresh(hass, runtime, weather_entity_id=WEATHER)
        try:
            for friendly_name, city in (("Coastal Forecast", "Coastal"), ("   ", "   ")):
                hass.states.async_set(
                    WEATHER, "cloudy", {"temperature_unit": "°C", "friendly_name": friendly_name}
                )
                await refresh.async_refresh()
                assert runtime.forecast_status == "ok"
                payload = runtime.forecast_payload
                assert payload is not None
                assert payload["city"]["name"] == city
        finally:
            await refresh.async_close()
            await async_stop_hass(hass, runtime)

    asyncio.run(scenario())


def test_forecast_schedule_coalesces_requests_made_while_one_is_in_flight(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        hass = await async_start_hass(tmp_path)
        calls: list[None] = []
        release = asyncio.Event()
        _register_forecasts(hass, calls, release)
        hass.states.async_set(WEATHER, "cloudy", {"temperature_unit": "°C"})
        runtime = NuveRuntime(serial="00-000-000000")
        refresh = ForecastRefresh(hass, runtime, weather_entity_id=WEATHER)
        try:
            refresh.schedule()
            await _until(lambda: len(calls) == 1)
            # Two more source updates arrive while the first fetch is in flight.
            refresh.schedule()
            refresh.schedule()
            await asyncio.sleep(0)
            assert len(calls) == 1

            release.set()
            await hass.async_block_till_done()
            # They collapse into exactly one follow-up fetch.
            assert len(calls) == 2
            assert runtime.forecast_status == "ok"
        finally:
            await refresh.async_close()
            await async_stop_hass(hass, runtime)

    asyncio.run(scenario())


def test_forecast_schedule_starts_again_after_a_refresh_that_already_finished(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        hass = await async_start_hass(tmp_path)
        calls: list[None] = []
        _register_forecasts(hass, calls)
        hass.states.async_set(WEATHER, "unavailable", {"temperature_unit": "°C"})
        runtime = NuveRuntime(serial="00-000-000000")
        refresh = ForecastRefresh(hass, runtime, weather_entity_id=WEATHER)
        try:
            # An unusable source finishes the refresh without ever suspending.
            refresh.schedule()
            await hass.async_block_till_done()
            assert runtime.forecast_status == "source_unavailable"
            assert calls == []

            hass.states.async_set(WEATHER, "cloudy", {"temperature_unit": "°C"})
            refresh.schedule()
            await hass.async_block_till_done()
            assert len(calls) == 1
            assert runtime.forecast_status == "ok"
        finally:
            await refresh.async_close()
            await async_stop_hass(hass, runtime)

    asyncio.run(scenario())


def test_forecast_backfills_today_only_from_a_fresh_observation(tmp_path: Path) -> None:
    async def scenario() -> None:
        hass = await async_start_hass(tmp_path)
        today = dt_util.now().date()
        rows = [
            # The provider dropped today's elapsed high.
            {"datetime": today.isoformat(), "templow": 10.0, "condition": "cloudy"},
            {
                "datetime": (today + timedelta(days=1)).isoformat(),
                "temperature": 18.0,
                "templow": 9.0,
                "condition": "sunny",
            },
        ]

        async def get_forecasts(call: ServiceCall) -> ServiceResponse:
            return {WEATHER: {"forecast": rows}}

        hass.services.async_register(
            "weather", "get_forecasts", get_forecasts, supports_response=SupportsResponse.ONLY
        )
        hass.states.async_set(
            WEATHER, "cloudy", {"temperature_unit": "°C", "humidity": 70, "temperature": 15.0}
        )
        runtime = NuveRuntime(serial="00-000-000000")
        refresh = ForecastRefresh(hass, runtime, weather_entity_id=WEATHER)
        try:
            runtime.async_set_outdoor_temperature(15.0, "Local", observed_at=datetime.now(UTC))
            assert runtime.outdoor_is_fresh
            await refresh.async_refresh()
            payload = runtime.forecast_payload
            assert payload is not None
            assert [row["temp"]["max"] for row in payload["list"]] == [15.0, 18.0]

            runtime.async_set_outdoor_temperature(
                15.0, "Local", observed_at=datetime.now(UTC) - STALE
            )
            assert runtime.outdoor_temperature_c == 15.0
            assert not runtime.outdoor_is_fresh
            await refresh.async_refresh()
            payload = runtime.forecast_payload
            assert payload is not None
            # Without a current observation today's row is incomplete and omitted.
            assert [row["temp"]["max"] for row in payload["list"]] == [18.0]
        finally:
            await refresh.async_close()
            await async_stop_hass(hass, runtime)

    asyncio.run(scenario())


def test_outdoor_conditions_rejects_empty_weather_values_and_preserves_updated_at() -> None:
    from custom_components.nuve_local.runtime.outdoor import ForecastCache, OutdoorConditions

    outdoor = OutdoorConditions()
    outdoor.update(
        18.0,
        "Garden",
        humidity_percent=None,
        weather={"description": "", "icon": "01d"},
        observed_at=datetime(2026, 12, 10, 9, 0, tzinfo=UTC),
        source="sensor",
    )
    assert outdoor.weather is None

    outdoor.update(
        18.0,
        "Garden",
        humidity_percent=None,
        weather={"description": "clear sky", "icon": "01d"},
        observed_at=datetime(2026, 12, 10, 9, 0, tzinfo=UTC),
        source="sensor",
    )
    assert outdoor.weather == {"description": "clear sky", "icon": "01d"}

    explicit = datetime(2020, 1, 1, 8, 0, tzinfo=UTC)
    cache = ForecastCache()
    cache.update({"list": []}, status="ok", updated_at=explicit)
    assert cache.updated_at == explicit
    cache.update(None, status="unavailable", updated_at=None)
    assert cache.updated_at is not None
    assert cache.updated_at > explicit
