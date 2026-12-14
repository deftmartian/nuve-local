"""Validated projection from Home Assistant weather data to Nuve firmware data."""

from __future__ import annotations

import copy
import math
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from homeassistant.const import UnitOfTemperature
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from .const import MAX_OUTDOOR_TEMPERATURE, MIN_OUTDOOR_TEMPERATURE

FORECAST_TYPE_DAILY = "daily"
FORECAST_TYPE_TWICE_DAILY = "twice_daily"

# The firmware page has exactly seven forecast slots.
FORECAST_DAYS = 7
# Firmware 1.5.8 discards a first row dated before the device's today and then
# writes at most seven slots, so one extra row keeps the seventh slot covered.
FIRMWARE_FORECAST_ROWS = FORECAST_DAYS + 1
# An out-of-range dt makes the firmware's weekday blank. With zero bounds and an
# empty icon the card shows the firmware's own unset state (no weekday, the
# clear-sky fallback icon, 0 / 0), which was confirmed on the device on
# 2026-12-13. The firmware never clears a slot it is not sent, so these rows
# replace stale days rather than forecast anything.
FIRMWARE_RESET_ROW: dict[str, Any] = {
    "dt": 10_000_000_000_000_000,
    "temp": {"day": 0, "min": 0, "max": 0},
    "humidity": 0,
    "weather": [{"icon": "", "description": ""}],
}
# A twice-daily night period stamped before this local time, with no daytime
# period stamped at or before it on the same date, began the previous evening
# (an "Overnight" period, or a night stamped at midnight).
_OVERNIGHT_CUTOFF = time(6)

SOURCE_FORECAST_DAY = "forecast_day"
SOURCE_FORECAST_NIGHT = "forecast_night"
SOURCE_OBSERVATION = "observation"
# Ties choose the most specific source: the day period for a high, the night
# period for a low, and the observation only when no forecast value matches.
_HIGH_RANK = {SOURCE_FORECAST_DAY: 0, SOURCE_FORECAST_NIGHT: 1, SOURCE_OBSERVATION: 2}
_LOW_RANK = {SOURCE_FORECAST_NIGHT: 0, SOURCE_FORECAST_DAY: 1, SOURCE_OBSERVATION: 2}

_CONDITION_ICONS: dict[str, tuple[str, str]] = {
    "sunny": ("01", "clear sky"),
    "clear-night": ("01", "clear sky"),
    "partlycloudy": ("02", "partly cloudy"),
    "cloudy": ("04", "cloudy"),
    "fog": ("50", "fog"),
    "rainy": ("10", "rain"),
    "pouring": ("09", "heavy rain"),
    "lightning": ("11", "thunderstorm"),
    "lightning-rainy": ("11", "thunderstorm with rain"),
    "snowy": ("13", "snow"),
    "snowy-rainy": ("13", "snow and rain"),
    # OpenWeather has no wind or hail icon of its own: squalls and other
    # atmosphere codes (7xx, including tornado) use 50, and freezing rain/hail
    # uses 13. Reuse only those already-allowlisted icon families.
    "windy": ("50", "windy"),
    "windy-variant": ("04", "windy and cloudy"),
    "hail": ("13", "hail"),
    "exceptional": ("50", "exceptional conditions"),
}


def display_location_name(value: Any) -> str | None:
    """Return a concise thermostat title from a weather entity name."""

    if not isinstance(value, str) or not (name := value.strip()):
        return None
    suffix = " forecast"
    # Compare the original tail, not a casefolded copy: casefolding can change
    # the length (a ligature expands), and the slice below indexes the original.
    if len(name) > len(suffix) and name[-len(suffix) :].casefold() == suffix:
        name = name[: -len(suffix)].rstrip()
    return name or None


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def _temperature_c(value: Any, unit: Any) -> float | None:
    numeric = _finite_number(value)
    if numeric is None or not isinstance(unit, str) or not unit:
        return None
    try:
        converted = TemperatureConverter.convert(
            numeric,
            unit,
            UnitOfTemperature.CELSIUS,
        )
    except TypeError, ValueError:
        return None
    return (
        round(converted, 2)
        if (
            math.isfinite(converted)
            and MIN_OUTDOOR_TEMPERATURE <= converted <= MAX_OUTDOOR_TEMPERATURE
        )
        else None
    )


def condition_weather(condition: Any, is_daytime: Any = None) -> dict[str, str] | None:
    """Return the firmware weather item for one HA condition."""

    if not isinstance(condition, str) or condition not in _CONDITION_ICONS:
        return None
    icon_base, description = _CONDITION_ICONS[condition]
    suffix = "n" if condition == "clear-night" or is_daytime is False else "d"
    return {"icon": f"{icon_base}{suffix}", "description": description}


def _bounded_number(value: Any, *, minimum: float, maximum: float) -> float | None:
    """Return one finite number inside an inclusive protocol range."""

    numeric = _finite_number(value)
    return numeric if numeric is not None and minimum <= numeric <= maximum else None


@dataclass(frozen=True, slots=True)
class ForecastDay:
    """One local date's validated forecast and where each bound came from.

    Providers report a day period's high and the following night's low; nothing
    orders the two (a warm front makes the night warmer than the day). The card
    shows their envelope, so ``low <= high`` holds by construction while the
    sources record which period supplied each bound.
    """

    date: date
    low: float
    high: float
    low_source: str
    high_source: str
    single_bound: bool
    weather: dict[str, str]
    humidity: float | None

    def provenance(self) -> dict[str, Any]:
        """Return the non-secret diagnostics record for this date."""

        return {
            "date": self.date.isoformat(),
            "low_source": self.low_source,
            "high_source": self.high_source,
            "single_bound": self.single_bound,
        }


@dataclass(frozen=True, slots=True)
class ForecastProjection:
    """A validated forecast payload with its non-wire provenance."""

    payload: dict[str, Any]
    source_type: str
    days: tuple[ForecastDay, ...] = field(default=())

    @property
    def row_count(self) -> int:
        """Return how many dated rows the payload carries."""

        return len(self.days)

    def provenance(self) -> list[dict[str, Any]]:
        """Return one diagnostics record per served date."""

        return [day.provenance() for day in self.days]


@dataclass(frozen=True, slots=True)
class _ForecastContext:
    zone: ZoneInfo
    today: date
    temperature_unit: Any
    current_temperature: float | None
    current_weather: dict[str, str] | None
    current_humidity: float | None


def _local_forecast_stamp(value: Any, zone: ZoneInfo) -> tuple[date, time | None] | None:
    """Return a forecast entry's local date, and its local time when it has one."""

    if not isinstance(value, str) or not value:
        return None
    if len(value) == 10:
        try:
            return date.fromisoformat(value), None
        except ValueError:
            return None
    parsed = dt_util.parse_datetime(value)
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=zone)
    try:
        local = parsed.astimezone(zone)
    except OverflowError, ValueError:
        # A stamp at the edge of the datetime range cannot be localised.
        return None
    return local.date(), local.time()


def _assemble_day(
    forecast_date: date,
    context: _ForecastContext,
    *,
    day_value: float | None,
    night_value: float | None,
    weather: dict[str, str] | None,
    humidity: float | None,
) -> ForecastDay | None:
    """Build one date from its forecast bounds, or None when nothing is usable."""

    candidates: list[tuple[float, str]] = []
    if day_value is not None:
        candidates.append((day_value, SOURCE_FORECAST_DAY))
    if night_value is not None:
        candidates.append((night_value, SOURCE_FORECAST_NIGHT))
    if forecast_date == context.today:
        # Today's elapsed period is often missing. Only a fresh observation may
        # stand in for it, and never for a later day.
        if len(candidates) < 2 and context.current_temperature is not None:
            candidates.append((context.current_temperature, SOURCE_OBSERVATION))
        weather = weather or context.current_weather
        if humidity is None:
            humidity = context.current_humidity
    if not candidates or weather is None:
        return None
    low = min(candidates, key=lambda item: (item[0], _LOW_RANK[item[1]]))
    high = max(candidates, key=lambda item: (item[0], -_HIGH_RANK[item[1]]))
    return ForecastDay(
        date=forecast_date,
        low=low[0],
        high=high[0],
        low_source=low[1],
        high_source=high[1],
        # Both numbers come from one value: a lone bound, or an equal stand-in.
        single_bound=low[1] == high[1],
        weather=weather,
        humidity=humidity,
    )


def _humidity(item: dict[str, Any]) -> float | None:
    return _bounded_number(item.get("humidity"), minimum=0, maximum=100)


def _daily_days(forecasts: list[Any], context: _ForecastContext) -> list[ForecastDay]:
    """Project HA daily rows: ``temperature`` is the day high, ``templow`` the night low."""

    days: dict[date, ForecastDay] = {}
    for item in forecasts:
        if not isinstance(item, dict):
            continue
        stamp = _local_forecast_stamp(item.get("datetime"), context.zone)
        if stamp is None or stamp[0] < context.today or stamp[0] in days:
            continue
        day = _assemble_day(
            stamp[0],
            context,
            day_value=_temperature_c(item.get("temperature"), context.temperature_unit),
            night_value=_temperature_c(item.get("templow"), context.temperature_unit),
            weather=condition_weather(item.get("condition"), item.get("is_daytime")),
            humidity=_humidity(item),
        )
        if day is not None:
            days[stamp[0]] = day
    return [days[item] for item in sorted(days)]


def _period_value(item: dict[str, Any], unit: Any) -> float | None:
    """Return a twice-daily period's bound: a night's templow, else its temperature."""

    if item["is_daytime"] is False:
        night_low = _temperature_c(item.get("templow"), unit)
        if night_low is not None:
            return night_low
    return _temperature_c(item.get("temperature"), unit)


def _twice_daily_periods(
    forecasts: list[Any], zone: ZoneInfo, unit: Any
) -> dict[tuple[date, bool], dict[str, Any]]:
    """Return the first usable day and night period for each local date they belong to."""

    stamped: list[tuple[date, time | None, bool, dict[str, Any]]] = []
    for item in forecasts:
        if not isinstance(item, dict) or not isinstance(item.get("is_daytime"), bool):
            continue
        # An unusable period must not hide a later usable one for the same slot.
        if _period_value(item, unit) is None:
            continue
        stamp = _local_forecast_stamp(item.get("datetime"), zone)
        if stamp is not None:
            stamped.append((stamp[0], stamp[1], item["is_daytime"], item))
    day_times: dict[date, list[time | None]] = {}
    for local_date, local_time, is_daytime, _ in stamped:
        if is_daytime:
            day_times.setdefault(local_date, []).append(local_time)
    periods: dict[tuple[date, bool], dict[str, Any]] = {}
    for local_date, local_time, is_daytime, item in stamped:
        owner = local_date
        if (
            not is_daytime
            and local_time is not None
            and local_time < _OVERNIGHT_CUTOFF
            and local_date > date.min
            and not any(
                day_time is None or day_time <= local_time
                for day_time in day_times.get(local_date, ())
            )
        ):
            owner = local_date - timedelta(days=1)
        periods.setdefault((owner, is_daytime), item)
    return periods


def _twice_daily_days(forecasts: list[Any], context: _ForecastContext) -> list[ForecastDay]:
    """Assemble each local date from its own day and night periods."""

    unit = context.temperature_unit
    periods = _twice_daily_periods(forecasts, context.zone, unit)
    days: list[ForecastDay] = []
    for forecast_date in sorted({owner for owner, _ in periods}):
        if forecast_date < context.today:
            continue
        day_period = periods.get((forecast_date, True))
        night_period = periods.get((forecast_date, False))
        day_value = night_value = None
        weather = humidity = None
        if night_period is not None:
            night_value = _period_value(night_period, unit)
            weather = condition_weather(night_period.get("condition"), False)
            humidity = _humidity(night_period)
        if day_period is not None:
            day_value = _period_value(day_period, unit)
            # The daytime condition and humidity describe the date when present.
            weather = condition_weather(day_period.get("condition"), True) or weather
            day_humidity = _humidity(day_period)
            humidity = day_humidity if day_humidity is not None else humidity
        day = _assemble_day(
            forecast_date,
            context,
            day_value=day_value,
            night_value=night_value,
            weather=weather,
            humidity=humidity,
        )
        if day is not None:
            days.append(day)
    return days


def _forecast_row(day: ForecastDay, zone: ZoneInfo) -> dict[str, Any]:
    row: dict[str, Any] = {
        "dt": int(datetime.combine(day.date, time(hour=12), zone).timestamp()),
        "temp": {"day": day.high, "min": day.low, "max": day.high},
        "weather": [dict(day.weather)],
    }
    if day.humidity is not None:
        row["humidity"] = day.humidity
    return row


def build_forecast(
    forecasts: Any,
    *,
    forecast_type: str = FORECAST_TYPE_DAILY,
    temperature_unit: Any,
    time_zone: str,
    city_name: str,
    country: str | None,
    current_temperature_c: Any = None,
    current_condition: Any = None,
    current_humidity: Any = None,
    now: datetime | None = None,
) -> ForecastProjection | None:
    """Return a validated forecast and its provenance, or None when nothing is usable."""

    if (
        not isinstance(forecasts, list)
        or not isinstance(city_name, str)
        or not city_name
        or forecast_type not in (FORECAST_TYPE_DAILY, FORECAST_TYPE_TWICE_DAILY)
    ):
        return None
    try:
        zone = ZoneInfo(time_zone)
    except KeyError, ZoneInfoNotFoundError:
        return None
    now_local = (now or dt_util.now()).astimezone(zone)
    context = _ForecastContext(
        zone=zone,
        today=now_local.date(),
        temperature_unit=temperature_unit,
        current_temperature=_bounded_number(
            current_temperature_c,
            minimum=MIN_OUTDOOR_TEMPERATURE,
            maximum=MAX_OUTDOOR_TEMPERATURE,
        ),
        current_weather=condition_weather(current_condition),
        current_humidity=_bounded_number(current_humidity, minimum=0, maximum=100),
    )
    if forecast_type == FORECAST_TYPE_TWICE_DAILY:
        days = _twice_daily_days(forecasts, context)
    else:
        days = _daily_days(forecasts, context)
    days = days[:FORECAST_DAYS]
    if not days:
        return None
    offset = now_local.utcoffset()
    payload = {
        "city": {
            "name": city_name,
            "country": country if isinstance(country, str) else "",
            "timezone": int(offset.total_seconds()) if offset is not None else 0,
        },
        "list": [_forecast_row(day, zone) for day in days],
    }
    return ForecastProjection(payload=payload, source_type=forecast_type, days=tuple(days))


def build_forecast_payload(forecasts: Any, **kwargs: Any) -> dict[str, Any] | None:
    """Return only the firmware-shaped payload of :func:`build_forecast`."""

    projection = build_forecast(forecasts, **kwargs)
    return projection.payload if projection is not None else None


def firmware_reset_row() -> dict[str, Any]:
    """Return one row that puts a firmware forecast slot back to its unset state."""

    return copy.deepcopy(FIRMWARE_RESET_ROW)


def firmware_empty_forecast_payload() -> dict[str, Any]:
    """Return the forecast response that resets every slot when no forecast is usable."""

    return {"list": [firmware_reset_row() for _ in range(FIRMWARE_FORECAST_ROWS)]}


def firmware_forecast_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Project canonical rows into the firmware's high-first, fully covered cards.

    Firmware 1.5.8 renders ``temp.min`` as the first, bold value and
    ``temp.max`` as the second value without labels. Swap only those two wire
    members so the card follows the conventional emphasized-high/low order.
    The canonical cache remains low/high for the labeled current-weather row.

    The firmware only overwrites as many slots as it receives, so the list is
    padded with reset rows; otherwise unused slots keep days from an earlier
    forecast.
    """

    projected = copy.deepcopy(payload)
    rows = projected.get("list")
    if not isinstance(rows, list):
        rows = []
    rows = rows[:FORECAST_DAYS]
    for row in rows:
        temperature = row.get("temp") if isinstance(row, dict) else None
        if not isinstance(temperature, dict):
            continue
        low = temperature.get("min")
        high = temperature.get("max")
        if (
            isinstance(low, int | float)
            and not isinstance(low, bool)
            and math.isfinite(low)
            and isinstance(high, int | float)
            and not isinstance(high, bool)
            and math.isfinite(high)
            and low <= high
        ):
            temperature["min"], temperature["max"] = high, low
    rows.extend(firmware_reset_row() for _ in range(FIRMWARE_FORECAST_ROWS - len(rows)))
    projected["list"] = rows
    return projected
