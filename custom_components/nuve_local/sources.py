"""Home Assistant weather sources projected into the thermostat's outdoor data."""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Callable, Mapping
from contextlib import suppress
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.components.weather import WeatherEntityFeature
from homeassistant.const import (
    ATTR_SUPPORTED_FEATURES,
    ATTR_UNIT_OF_MEASUREMENT,
    UnitOfTemperature,
)
from homeassistant.core import State, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_state_report_event,
    async_track_time_interval,
)
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from .const import (
    FORECAST_REFRESH_MINUTES,
    FORECAST_REQUEST_TIMEOUT_SECONDS,
    MAX_OUTDOOR_TEMPERATURE,
    MIN_OUTDOOR_TEMPERATURE,
    OUTDOOR_RECHECK_SECONDS,
)
from .runtime.outdoor import observation_is_fresh
from .weather import (
    FORECAST_DAYS,
    FORECAST_TYPE_DAILY,
    FORECAST_TYPE_TWICE_DAILY,
    ForecastProjection,
    build_forecast,
    condition_weather,
    display_location_name,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .runtime import NuveRuntime

_LOGGER = logging.getLogger(__name__)


def validated_outdoor_temperature_c(value: Any, unit: Any) -> float:
    """Convert one explicitly unit-tagged outdoor observation to safe Celsius."""

    if not isinstance(unit, str) or not unit:
        raise ValueError("outdoor temperature is missing its unit")
    value_c = TemperatureConverter.convert(float(value), unit, UnitOfTemperature.CELSIUS)
    if (
        not math.isfinite(value_c)
        or not MIN_OUTDOOR_TEMPERATURE <= value_c <= MAX_OUTDOOR_TEMPERATURE
    ):
        raise ValueError("outdoor temperature is outside the validated range")
    return value_c


def validated_humidity(value: Any) -> float | None:
    """Return one finite relative-humidity percentage when present."""

    try:
        humidity = float(value) if value is not None else None
    except TypeError, ValueError:
        return None
    if humidity is None or not math.isfinite(humidity) or not 0 <= humidity <= 100:
        return None
    return humidity


UNUSABLE_STATES = frozenset({"unknown", "unavailable"})


def supported_forecast_types(attributes: Mapping[str, Any]) -> tuple[str, ...]:
    """Return the forecast types to request, in preference order.

    Uses only the standard weather-entity feature flags, so any provider that
    offers daily or twice-daily forecasts works; hourly-only entities get none.
    """

    features = attributes.get(ATTR_SUPPORTED_FEATURES)
    if not isinstance(features, int) or isinstance(features, bool):
        return ()
    forecast_types: list[str] = []
    if features & WeatherEntityFeature.FORECAST_DAILY:
        forecast_types.append(FORECAST_TYPE_DAILY)
    if features & WeatherEntityFeature.FORECAST_TWICE_DAILY:
        forecast_types.append(FORECAST_TYPE_TWICE_DAILY)
    return tuple(forecast_types)


def _weather_conditions(
    weather_state: State | None, *, now: datetime
) -> tuple[dict[str, str] | None, dict[str, str] | None, float | None]:
    """Return the weather entity's own conditions, and the conditions and humidity it lends.

    The override sensor borrows humidity and conditions only from a weather
    entity that is itself usable and current; a stale or unavailable one would
    attach old weather to a fresh temperature.
    """

    if weather_state is None or weather_state.state in UNUSABLE_STATES:
        return None, None, None
    own = condition_weather(weather_state.state)
    if not observation_is_fresh(weather_state.last_reported, now=now):
        return own, None, None
    return own, own, validated_humidity(weather_state.attributes.get("humidity"))


def register_outdoor_updates(
    hass: HomeAssistant,
    runtime: NuveRuntime,
    *,
    outdoor_entity_id: str | None,
    weather_entity_id: str | None,
) -> list[Callable[[], None]]:
    """Project configured HA states into the thermostat's outdoor observation.

    The override sensor wins while it is fresh; when it stops reporting, a fresh
    weather entity takes over. When neither is fresh, the most preferred usable
    source is kept (and reported stale) so diagnostics still show its last value.
    Sources are re-checked on every state event and on a short timer, because a
    source going quiet produces no event of its own.
    """

    runtime.outdoor_sources_configured = True
    last_projection: tuple[Any, ...] | None = None
    last_published_fresh: bool | None = None

    def select_projection() -> tuple[Any, ...] | None:
        now = dt_util.utcnow()
        weather_state = hass.states.get(weather_entity_id) if weather_entity_id else None
        weather_item, lent_item, lent_humidity = _weather_conditions(weather_state, now=now)
        weather_location = (
            display_location_name(weather_state.name) if weather_state is not None else None
        )
        # Preference order: the override sensor, then the weather entity.
        sources = []
        if outdoor_entity_id:
            sensor = hass.states.get(outdoor_entity_id)
            if sensor is not None:
                sources.append(
                    (
                        sensor,
                        sensor.state,
                        sensor.attributes.get(ATTR_UNIT_OF_MEASUREMENT),
                        "override_sensor",
                    )
                )
        if weather_entity_id and weather_state is not None:
            sources.append(
                (
                    weather_state,
                    weather_state.attributes.get("temperature"),
                    weather_state.attributes.get("temperature_unit"),
                    "weather_entity",
                )
            )
        usable: list[tuple[Any, ...]] = []
        for state, value, unit, source in sources:
            if state.state in UNUSABLE_STATES:
                continue
            try:
                value_c = validated_outdoor_temperature_c(value, unit)
            except HomeAssistantError, TypeError, ValueError:
                continue
            override = source == "override_sensor"
            humidity = validated_humidity(state.attributes.get("humidity"))
            if humidity is None and override:
                humidity = lent_humidity
            projection = (
                value_c,
                weather_location or state.name,
                humidity,
                lent_item if override else weather_item,
                state.last_reported,
                source,
            )
            if observation_is_fresh(state.last_reported, now=now):
                return projection
            usable.append(projection)
        return usable[0] if usable else None

    def project(projection: tuple[Any, ...] | None) -> None:
        nonlocal last_projection, last_published_fresh
        last_projection = projection
        if projection is None:
            runtime.async_set_outdoor_temperature(None, "Local weather unavailable")
        else:
            value_c, name, humidity, weather, observed_at, source = projection
            runtime.async_set_outdoor_temperature(
                value_c,
                name,
                humidity_percent=humidity,
                weather=weather,
                observed_at=observed_at,
                source=source,
            )
        last_published_fresh = runtime.outdoor_is_fresh

    @callback
    def update_outdoor_temperature(*_: Any) -> None:
        project(select_projection())

    @callback
    def recheck_outdoor_freshness(*_: Any) -> None:
        # Time alone can make the projected source stale or another source the right
        # choice. Publish only a real change (a different selection, or freshness
        # expiring), so entities are not rewritten every minute.
        projection = select_projection()
        if projection != last_projection or runtime.outdoor_is_fresh != last_published_fresh:
            project(projection)

    update_outdoor_temperature()
    source_entity_ids = [
        entity_id for entity_id in (outdoor_entity_id, weather_entity_id) if entity_id
    ]
    return [
        async_track_state_change_event(hass, source_entity_ids, update_outdoor_temperature),
        async_track_state_report_event(hass, source_entity_ids, update_outdoor_temperature),
        async_track_time_interval(
            hass,
            recheck_outdoor_freshness,
            timedelta(seconds=OUTDOOR_RECHECK_SECONDS),
            name="Nuve Local outdoor freshness check",
        ),
    ]


class ForecastRefresh:
    """Bound, coalesced daily-forecast projection owned by one config entry."""

    def __init__(
        self,
        hass: HomeAssistant,
        runtime: NuveRuntime,
        *,
        weather_entity_id: str,
    ) -> None:
        self._hass = hass
        self._runtime = runtime
        self._weather_entity_id = weather_entity_id
        self._lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        self._repeat = False
        self._closed = False
        self._unsubs: list[Callable[[], None]] = []

    def listen(self) -> None:
        """Subscribe to source updates after the first bounded refresh."""

        @callback
        def refresh_forecast_from_source(*_: Any) -> None:
            self.schedule()

        self._unsubs.append(
            async_track_state_change_event(
                self._hass,
                [self._weather_entity_id],
                refresh_forecast_from_source,
            )
        )
        self._unsubs.append(
            async_track_time_interval(
                self._hass,
                refresh_forecast_from_source,
                timedelta(minutes=FORECAST_REFRESH_MINUTES),
                name="Nuve Local daily forecast refresh",
            )
        )

    def schedule(self) -> None:
        """Start or coalesce one in-flight refresh."""

        if self._closed:
            return
        if self._task is not None and not self._task.done():
            self._repeat = True
            return
        self._task = self._hass.async_create_task(
            self._run_until_quiet(),
            "Refresh Nuve Local daily forecast after source update",
        )

    async def _run_until_quiet(self) -> None:
        try:
            while not self._closed:
                self._repeat = False
                await self.async_refresh()
                if not self._repeat:
                    return
        finally:
            self._task = None

    async def async_refresh(self) -> None:
        """Fetch one bounded forecast without blocking the listener.

        Daily rows are preferred because providers aggregate them per calendar
        day. When the entity also offers twice-daily periods and the daily rows
        cover fewer than seven dates, the source that covers more dates wins
        (ties keep daily).
        """

        if self._closed:
            return
        async with self._lock:
            if self._closed:
                return
            source = self._hass.states.get(self._weather_entity_id)
            if source is None or source.state in UNUSABLE_STATES:
                self._runtime.async_set_forecast(None, status="source_unavailable")
                return
            forecast_types = supported_forecast_types(source.attributes)
            if not forecast_types:
                self._runtime.async_set_forecast(None, status="unsupported_forecast_type")
                return
            best: ForecastProjection | None = None
            failure: str | None = None
            deadline = asyncio.get_running_loop().time() + FORECAST_REQUEST_TIMEOUT_SECONDS
            for forecast_type in forecast_types:
                try:
                    projection = await self._async_project(source, forecast_type, deadline)
                except TimeoutError:
                    _LOGGER.warning(
                        "Timed out refreshing the configured %s weather forecast", forecast_type
                    )
                    failure = failure or "source_timeout"
                    # The shared budget is spent; a fallback cannot run either.
                    break
                except Exception:  # Source integrations can fail independently of Nuve.
                    _LOGGER.warning(
                        "Unable to refresh the configured %s weather forecast", forecast_type
                    )
                    failure = failure or "source_error"
                    continue
                if projection is not None and (
                    best is None or projection.row_count > best.row_count
                ):
                    best = projection
                if best is not None and best.row_count >= FORECAST_DAYS:
                    break
            if best is not None:
                self._runtime.async_set_forecast(
                    best.payload,
                    status="ok",
                    source_type=best.source_type,
                    provenance=best.provenance(),
                )
            else:
                self._runtime.async_set_forecast(None, status=failure or "invalid_or_empty")

    async def _async_project(
        self, source: State, forecast_type: str, deadline: float
    ) -> ForecastProjection | None:
        """Fetch and validate one forecast type before the refresh deadline."""

        async with asyncio.timeout_at(deadline):
            response = await self._hass.services.async_call(
                "weather",
                "get_forecasts",
                {"type": forecast_type},
                blocking=True,
                target={"entity_id": self._weather_entity_id},
                return_response=True,
            )
        if not isinstance(response, dict):
            raise TypeError("weather forecast service returned no response mapping")
        entity_response = response.get(self._weather_entity_id)
        forecasts = entity_response.get("forecast") if isinstance(entity_response, dict) else None
        return build_forecast(
            forecasts,
            forecast_type=forecast_type,
            temperature_unit=source.attributes.get("temperature_unit"),
            time_zone=self._hass.config.time_zone,
            city_name=display_location_name(source.name) or source.name,
            country=getattr(self._hass.config, "country", None),
            # Only a fresh observation may stand in for today's missing
            # forecast bound; a stale one would invent today's weather.
            current_temperature_c=(
                self._runtime.outdoor_temperature_c if self._runtime.outdoor_is_fresh else None
            ),
            current_condition=source.state,
            current_humidity=validated_humidity(source.attributes.get("humidity")),
        )

    async def async_close(self) -> None:
        """Cancel the in-flight refresh and release source subscriptions."""

        if self._closed:
            return
        self._closed = True
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        task = self._task
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        self._task = None
