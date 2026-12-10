"""Pure validators for the Home Assistant command surface."""

from __future__ import annotations

import copy
import math
from collections.abc import Callable, Collection
from typing import Any, Literal

from .const import (
    BACKLIGHT_KEYS,
    DISPLAY_SETTINGS_KEYS,
    FAN_MODE_IDS,
    MAX_AUTO_TEMPERATURE,
    MAX_FAN_WORKING_PER_HOUR,
    MAX_TARGET_TEMPERATURE,
    MIN_AUTO_TEMPERATURE,
    MIN_FAN_WORKING_PER_HOUR,
    MIN_TARGET_TEMPERATURE,
    TARGET_TEMPERATURE_STEP,
)
from .errors import ControlNotReadyError
from .models import NuveMode
from .protocol import DEVICE_SETTINGS_KEYS, NuveProtocolError, normalize_night_mode_time

CONTROL_SAFE_MODES = frozenset({NuveMode.COOL, NuveMode.HEAT, NuveMode.AUTO, NuveMode.OFF})
_SAFE_MODE_IDS = frozenset(int(mode) for mode in CONTROL_SAFE_MODES)

# The two firmware display grids. The Home QV4 handlers step the active slider by
# one display degree of the thermostat's own ``settings.temperatureUnit``: whole
# Celsius (0), or whole Fahrenheit (1), which the firmware writes as its exact
# canonical-Celsius conversion (74 F as 23.333... C). The climate entity selects
# the grid from the device unit, not from Home Assistant's display unit.
TemperatureGrid = Literal["celsius", "fahrenheit"]
CELSIUS_GRID: tuple[TemperatureGrid, ...] = ("celsius",)
FAHRENHEIT_GRID: tuple[TemperatureGrid, ...] = ("fahrenheit",)
FIRMWARE_GRIDS: tuple[TemperatureGrid, ...] = ("celsius", "fahrenheit")
DEVICE_UNIT_FAHRENHEIT = 1


def device_temperature_grid(temperature_unit: Any) -> tuple[TemperatureGrid, ...]:
    """Return the firmware slider grid for a device ``settings.temperatureUnit``."""

    return FAHRENHEIT_GRID if temperature_unit == DEVICE_UNIT_FAHRENHEIT else CELSIUS_GRID


# Representation error tolerated when matching a grid stop. Home Assistant's own
# unit conversion divides by 1.8, which is inexact in binary floating point.
_GRID_TOLERANCE = 1e-7


def _grid_stop_celsius(temperature: float, grid: TemperatureGrid) -> float | None:
    """Return the exact canonical Celsius of the grid stop at ``temperature``."""

    display = temperature if grid == "celsius" else temperature * 9.0 / 5.0 + 32.0
    stop = round(display / TARGET_TEMPERATURE_STEP) * TARGET_TEMPERATURE_STEP
    if not math.isclose(display, stop, abs_tol=_GRID_TOLERANCE):
        return None
    return float(stop) if grid == "celsius" else (stop - 32.0) * 5.0 / 9.0


def validated_command_celsius(
    value: Any,
    *,
    minimum: float,
    maximum: float,
    grids: Collection[TemperatureGrid] = FIRMWARE_GRIDS,
) -> float:
    """Return one canonical-Celsius grid stop inside an exact Celsius range.

    The value must lie on one of ``grids``; the result is snapped to that stop's
    exact canonical value so a Home Assistant unit round trip cannot leak
    representation error onto the wire. The range is always the firmware's
    Celsius range, so a Fahrenheit stop outside it (64 F < 18 C) is rejected.
    """

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("invalid command temperature")
    temperature = float(value)
    if not math.isfinite(temperature):
        raise ValueError("invalid command temperature")
    canonical = next(
        (
            stop
            for grid in FIRMWARE_GRIDS
            if grid in grids and (stop := _grid_stop_celsius(temperature, grid)) is not None
        ),
        None,
    )
    if canonical is None or not minimum <= canonical <= maximum:
        raise ValueError("invalid command temperature")
    return canonical


def nearest_grid_stop_celsius(
    value: Any,
    *,
    minimum: float,
    maximum: float,
    grid: TemperatureGrid,
) -> float:
    """Return the nearest canonical-Celsius stop on ``grid`` inside the range.

    Used only when Home Assistant displays a different unit than the device:
    whole Fahrenheit cannot express a whole-Celsius stop (22 C is 71.6 F) and
    vice versa, so a displayed value is snapped to the device's own nearest
    slider stop instead of being rejected. The stop must still lie in range.
    """

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("invalid command temperature")
    temperature = float(value)
    if not math.isfinite(temperature):
        raise ValueError("invalid command temperature")
    display = temperature if grid == "celsius" else temperature * 9.0 / 5.0 + 32.0
    stop = round(display / TARGET_TEMPERATURE_STEP) * TARGET_TEMPERATURE_STEP
    canonical = float(stop) if grid == "celsius" else (stop - 32.0) * 5.0 / 9.0
    if not minimum <= canonical <= maximum:
        raise ValueError("invalid command temperature")
    return canonical


def _int_in(value: Any, low: int, high: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and low <= value <= high


def _unit_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
        and 0 <= float(value) <= 1
    )


def _night_time(value: Any) -> bool:
    try:
        normalize_night_mode_time(value, name="time")
    except NuveProtocolError:
        return False
    return True


_SETTINGS_FIELD_CHECKS: dict[str, Callable[[Any], bool]] = {
    "brightness": lambda v: _int_in(v, 0, 100),
    "speaker": lambda v: _int_in(v, 0, 100),
    "brightness_mode": lambda v: _int_in(v, 0, 1),
    "temperatureUnit": lambda v: _int_in(v, 0, 1),
    "timeFormat": lambda v: _int_in(v, 0, 1),
    "currentTimezone": lambda v: isinstance(v, str),
    "nightModeStart": _night_time,
    "nightModeEnd": _night_time,
    **{
        key: lambda v: isinstance(v, bool)
        for key in (
            "effectDst",
            "sleepModeLogo",
            "tofEnabled",
            "ledBlinkingEnabled",
            "setTimeAuto",
            "nightModeEnabled",
        )
    },
}
_BACKLIGHT_FIELD_CHECKS: dict[str, Callable[[Any], bool]] = {
    "on": lambda v: isinstance(v, bool),
    "hue": _unit_number,
    "value": _unit_number,
    "shadeIndex": lambda v: _int_in(v, 0, 5),
}


def valid_mode_id(value: Any) -> bool:
    """Return whether a mode id names a mode HA may command."""

    return isinstance(value, int) and not isinstance(value, bool) and value in _SAFE_MODE_IDS


def valid_fan(value: Any) -> bool:
    """Return whether a fan object is the exact mode/circulation pair."""

    return (
        isinstance(value, dict)
        and set(value) == {"mode", "workingPerHour"}
        and isinstance(value["mode"], int)
        and not isinstance(value["mode"], bool)
        and value["mode"] in FAN_MODE_IDS
        and _int_in(value["workingPerHour"], MIN_FAN_WORKING_PER_HOUR, MAX_FAN_WORKING_PER_HOUR)
    )


def _known_fields_valid(value: dict[str, Any], checks: dict[str, Callable[[Any], bool]]) -> bool:
    """Validate every recognized field; unrecognized device fields pass through."""

    return all(checks[key](item) for key, item in value.items() if key in checks)


def valid_backlight(value: Any, *, complete: bool) -> bool:
    """Return whether a backlight object is valid, whole when ``complete``.

    A complete object comes from the device's own upload, which the protocol
    layer accepts with additional firmware keys. Those keys must survive the
    command journal unchanged, so a complete object is a validated superset.
    HA-originated partial changes remain restricted to the known keys.
    """

    if not isinstance(value, dict) or not value:
        return False
    keys = set(value)
    if not (keys >= BACKLIGHT_KEYS if complete else keys <= BACKLIGHT_KEYS):
        return False
    return _known_fields_valid(value, _BACKLIGHT_FIELD_CHECKS)


def valid_device_settings(value: Any, *, complete: bool) -> bool:
    """Return whether a settings subsection is valid, whole when ``complete``.

    As with ``valid_backlight``, a complete subsection may carry additional
    device keys exactly as accepted by ``protocol._validate_device_settings``.
    """

    if not isinstance(value, dict) or not value:
        return False
    keys = set(value)
    if not (keys >= DEVICE_SETTINGS_KEYS if complete else keys <= DISPLAY_SETTINGS_KEYS):
        return False
    if not _known_fields_valid(value, _SETTINGS_FIELD_CHECKS):
        return False
    # A whole subsection with night mode enabled must keep distinct night-mode
    # times. A disabled, never-configured interval may legitimately be equal on
    # the device and is carried through unrelated writes unchanged. Partial
    # changes are checked after merging into the baseline.
    return (
        not complete or value.get("nightModeEnabled") is False or not _night_mode_times_equal(value)
    )


def _night_mode_times_equal(settings: dict[str, Any]) -> bool:
    """Return whether start and end name the same minute (raises when malformed)."""

    return normalize_night_mode_time(
        settings.get("nightModeStart"), name="nightModeStart"
    ) == normalize_night_mode_time(settings.get("nightModeEnd"), name="nightModeEnd")


def validated_settings_changes(changes: dict[str, Any]) -> dict[str, Any]:
    """Return a deep copy of one exact HA settings command, or raise ControlNotReadyError."""

    if not changes or not set(changes).issubset(
        {"temp", "mode_id", "fan", "backlight", "settings"}
    ):
        raise ControlNotReadyError
    if "fan" in changes and len(changes) != 1:
        raise ControlNotReadyError
    if ({"backlight", "settings"} & set(changes)) and len(changes) != 1:
        raise ControlNotReadyError
    validated = copy.deepcopy(changes)
    if "temp" in validated:
        try:
            validated["temp"] = validated_command_celsius(
                validated["temp"],
                minimum=MIN_TARGET_TEMPERATURE,
                maximum=MAX_TARGET_TEMPERATURE,
            )
        except ValueError:
            raise ControlNotReadyError from None
    if "mode_id" in validated and not valid_mode_id(validated["mode_id"]):
        raise ControlNotReadyError
    if "fan" in validated and not valid_fan(validated["fan"]):
        raise ControlNotReadyError
    if "backlight" in validated:
        backlight = validated["backlight"]
        if not valid_backlight(backlight, complete=False):
            raise ControlNotReadyError
        for key in ("hue", "value"):
            if key in backlight:
                backlight[key] = float(backlight[key])
    if "settings" in validated:
        if not valid_device_settings(validated["settings"], complete=False):
            raise ControlNotReadyError
        _normalize_night_mode_times(validated["settings"])
    return validated


def _normalize_night_mode_times(settings: dict[str, Any]) -> None:
    """Store minute times in the device's HH:MM:00 upload form.

    One identity keeps the command, its journal and the confirming upload
    exactly comparable.
    """

    for key in ("nightModeStart", "nightModeEnd"):
        if key in settings:
            settings[key] = normalize_night_mode_time(settings[key], name=key) + ":00"


def expand_settings_changes(baseline: dict[str, Any], changes: dict[str, Any]) -> dict[str, Any]:
    """Expand a display subsection into the complete field-owning object."""

    expanded = copy.deepcopy(changes)
    for section in ("backlight", "settings"):
        if section not in expanded:
            continue
        current = baseline.get(section)
        if not isinstance(current, dict):
            raise ControlNotReadyError
        merged = copy.deepcopy(current)
        merged.update(expanded[section])
        expanded[section] = merged
    settings = expanded.get("settings")
    if isinstance(settings, dict):
        requested = changes["settings"]
        # Equal times are rejected only when they would describe an active or
        # edited interval, as the device's night-mode page does. An unrelated
        # write must not be blocked by the device's own unconfigured interval.
        night_mode_touched = (
            "nightModeStart" in requested
            or "nightModeEnd" in requested
            or requested.get("nightModeEnabled") is True
            or settings.get("nightModeEnabled") is not False
        )
        try:
            equal = _night_mode_times_equal(settings)
        except NuveProtocolError as err:
            raise ControlNotReadyError from err
        if equal and night_mode_touched:
            raise ControlNotReadyError
    return expanded


def validated_auto_changes(changes: dict[str, Any]) -> dict[str, Any]:
    """Return validated Auto bounds, or raise ControlNotReadyError."""

    if not changes or not set(changes).issubset({"auto_temp_low", "auto_temp_high"}):
        raise ControlNotReadyError
    validated: dict[str, Any] = {}
    for key, value in changes.items():
        try:
            validated[key] = validated_command_celsius(
                value,
                minimum=MIN_AUTO_TEMPERATURE,
                maximum=MAX_AUTO_TEMPERATURE,
            )
        except ValueError:
            raise ControlNotReadyError from None
    return validated
