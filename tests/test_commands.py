"""Tests for the command validators shared by the runtime and the journal."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from custom_components.nuve_local.commands import (
    _SETTINGS_FIELD_CHECKS,
    expand_settings_changes,
    nearest_grid_stop_celsius,
    valid_backlight,
    valid_device_settings,
    valid_fan,
    valid_mode_id,
    validated_auto_changes,
    validated_command_celsius,
    validated_settings_changes,
)
from custom_components.nuve_local.const import BACKLIGHT_KEYS, DISPLAY_SETTINGS_KEYS
from custom_components.nuve_local.errors import ControlNotReadyError
from custom_components.nuve_local.protocol import (
    DEVICE_SETTINGS_KEYS,
    NuveProtocolError,
    parse_settings_upload,
)
from custom_components.nuve_local.runtime.rules import values_match
from custom_components.nuve_local.storage import _validate_uncertain_desired
from tests.helpers import settings_upload

BACKLIGHT = {"on": True, "hue": 0.5, "value": 1, "shadeIndex": 5}


def test_settings_field_table_covers_every_device_setting() -> None:
    assert set(_SETTINGS_FIELD_CHECKS) == DEVICE_SETTINGS_KEYS
    assert DISPLAY_SETTINGS_KEYS <= DEVICE_SETTINGS_KEYS


@pytest.mark.parametrize(
    ("value", "ok"),
    [
        (1, True),
        (2, True),
        (3, True),
        (5, True),
        (0, False),
        (4, False),
        (6, False),
        (True, False),
        (1.0, False),
        ("1", False),
    ],
)
def test_mode_id(value: Any, ok: bool) -> None:
    assert valid_mode_id(value) is ok


@pytest.mark.parametrize(
    ("value", "ok"),
    [
        ({"mode": 1, "workingPerHour": 40}, True),
        ({"mode": 3, "workingPerHour": 40}, False),
        ({"mode": 1, "workingPerHour": 9}, False),
        ({"mode": 1, "workingPerHour": 61}, False),
        ({"mode": True, "workingPerHour": 40}, False),
        ({"mode": 1, "workingPerHour": 40.0}, False),
        ({"mode": 1}, False),
        ({"mode": 1, "workingPerHour": 40, "extra": 1}, False),
        (None, False),
    ],
)
def test_fan_is_validated_identically_at_runtime_and_in_the_journal(value: Any, ok: bool) -> None:
    assert valid_fan(value) is ok
    if ok:
        validated_settings_changes({"fan": value})
        _validate_uncertain_desired("settings", {"fan": value})
    else:
        with pytest.raises(ControlNotReadyError):
            validated_settings_changes({"fan": value})
        with pytest.raises(NuveProtocolError):
            _validate_uncertain_desired("settings", {"fan": value})


def _backlight(**changes: Any) -> dict[str, Any]:
    return {**BACKLIGHT, **changes}


@pytest.mark.parametrize(
    ("value", "ok"),
    [
        (_backlight(), True),
        (_backlight(hue=1.5), False),
        (_backlight(value=-0.1), False),
        (_backlight(value=float("nan")), False),
        (_backlight(on=1), False),
        (_backlight(shadeIndex=6), False),
        (_backlight(shadeIndex=True), False),
        ({k: v for k, v in BACKLIGHT.items() if k != "on"}, False),
    ],
)
def test_complete_backlight_matches_between_runtime_and_journal(value: Any, ok: bool) -> None:
    assert valid_backlight(value, complete=True) is ok
    if ok:
        _validate_uncertain_desired("settings", {"backlight": value})
    else:
        with pytest.raises(NuveProtocolError):
            _validate_uncertain_desired("settings", {"backlight": value})


@pytest.mark.parametrize(
    ("value", "ok"),
    [
        ({"on": False}, True),
        ({"hue": 1}, True),
        ({"shadeIndex": 0, "value": 0.25}, True),
        ({}, False),
        ({"unknown": 1}, False),
        ({"hue": 2}, False),
    ],
)
def test_partial_backlight_is_validated_and_coerced_at_runtime(value: Any, ok: bool) -> None:
    assert valid_backlight(value, complete=False) is ok
    if not ok:
        with pytest.raises(ControlNotReadyError):
            validated_settings_changes({"backlight": copy.deepcopy(value)})
        return
    validated = validated_settings_changes({"backlight": copy.deepcopy(value)})
    assert all(isinstance(validated["backlight"][k], float) for k in ("hue", "value") if k in value)


def test_device_settings_partial_and_complete() -> None:
    complete = copy.deepcopy(settings_upload("00-000-000000")["settings"])
    assert valid_device_settings(complete, complete=True)
    _validate_uncertain_desired("settings", {"settings": complete})
    assert not valid_device_settings(complete, complete=False)  # not a display subset

    assert valid_device_settings({"brightness": 50, "nightModeStart": "21:30"}, complete=False)
    for bad in (
        {"brightness": 101},
        {"brightness_mode": 2},
        {"timeFormat": True},
        {"tofEnabled": 1},
        {"nightModeEnd": "24:00"},
        {"speaker": 50},  # not a runtime-writable field
    ):
        assert not valid_device_settings(bad, complete=False)

    same_times = {
        **complete,
        "nightModeEnabled": True,
        "nightModeStart": "22:00",
        "nightModeEnd": "22:00:00",
    }
    assert not valid_device_settings(same_times, complete=True)
    with pytest.raises(NuveProtocolError):
        _validate_uncertain_desired("settings", {"settings": same_times})
    # A disabled, never-configured interval is the device's own valid state; an
    # unrelated write journals it unchanged and must survive restart.
    unconfigured = {**same_times, "nightModeEnabled": False}
    assert valid_device_settings(unconfigured, complete=True)
    _validate_uncertain_desired("settings", {"settings": unconfigured})
    for key, bad in (("speaker", 101), ("temperatureUnit", 2), ("currentTimezone", 5)):
        with pytest.raises(NuveProtocolError):
            _validate_uncertain_desired("settings", {"settings": {**complete, key: bad}})


def test_complete_sections_accept_device_extra_keys_like_the_protocol() -> None:
    """Extra firmware keys accepted at ingestion must not latch the journal."""

    upload = settings_upload("00-000-000000")
    upload["settings"]["futureFirmwareKey"] = {"nested": [1, 2]}
    upload["backlight"]["futureFirmwareKey"] = 3
    parsed = parse_settings_upload(upload, serial="00-000-000000")

    for section in ("settings", "backlight"):
        complete = parsed[section]
        checker = valid_device_settings if section == "settings" else valid_backlight
        assert checker(complete, complete=True)
        _validate_uncertain_desired("settings", {section: copy.deepcopy(complete)})

    # A complete section still requires every known key and validates them.
    missing = {k: v for k, v in parsed["settings"].items() if k != "brightness"}
    assert not valid_device_settings(missing, complete=True)
    assert not valid_device_settings({**parsed["settings"], "brightness": 101}, complete=True)
    # HA-originated partial changes stay restricted to the known display keys.
    assert not valid_backlight({"futureFirmwareKey": 1}, complete=False)


def test_night_mode_command_times_are_normalized_to_device_form() -> None:
    validated = validated_settings_changes(
        {"settings": {"nightModeStart": "21:30", "nightModeEnd": "06:15:00"}}
    )
    assert validated["settings"] == {"nightModeStart": "21:30:00", "nightModeEnd": "06:15:00"}

    baseline = settings_upload("00-000-000000")
    expanded = expand_settings_changes(baseline, validated)
    # The device upload of the same minute compares equal to the command.
    upload_echo = copy.deepcopy(expanded["settings"])
    upload_echo["nightModeStart"] = "21:30"
    assert values_match(expanded, {"settings": upload_echo})


@pytest.mark.parametrize("value", [True, False, "21", None])
def test_command_temperatures_reject_non_numbers_even_inside_the_range(value: Any) -> None:
    # Booleans are Python ints; a range containing 0 and 1 isolates the type check.
    with pytest.raises(ValueError, match="invalid command temperature"):
        validated_command_celsius(value, minimum=0.0, maximum=40.0)
    with pytest.raises(ValueError, match="invalid command temperature"):
        validated_command_celsius(value, minimum=0.0, maximum=40.0, grids=("celsius",))
    for grid in ("celsius", "fahrenheit"):
        with pytest.raises(ValueError, match="invalid command temperature"):
            nearest_grid_stop_celsius(value, minimum=-20.0, maximum=40.0, grid=grid)


def test_command_temperatures_accept_the_integers_a_boolean_would_alias() -> None:
    assert validated_command_celsius(0, minimum=0.0, maximum=40.0) == 0.0
    assert validated_command_celsius(1, minimum=0.0, maximum=40.0) == 1.0
    assert nearest_grid_stop_celsius(1, minimum=-20.0, maximum=40.0, grid="celsius") == 1.0


@pytest.mark.parametrize("complete", [True, False])
@pytest.mark.parametrize("value", [{}, None, [], ["on"], ["brightness"], "on"])
def test_empty_or_non_object_sections_are_rejected(value: Any, complete: bool) -> None:
    assert valid_backlight(value, complete=complete) is False
    assert valid_device_settings(value, complete=complete) is False


@pytest.mark.parametrize("section", ["backlight", "settings"])
def test_empty_section_command_is_rejected(section: str) -> None:
    with pytest.raises(ControlNotReadyError):
        validated_settings_changes({section: {}})


EVERY_DISPLAY_SETTING = {
    "brightness": 50,
    "brightness_mode": 1,
    "timeFormat": 0,
    "tofEnabled": True,
    "ledBlinkingEnabled": False,
    "nightModeEnabled": True,
    "nightModeStart": "22:00",
    "nightModeEnd": "06:00",
}


def test_partial_sections_accept_exactly_every_writable_key() -> None:
    assert set(BACKLIGHT) == BACKLIGHT_KEYS
    assert valid_backlight(dict(BACKLIGHT), complete=False) is True
    assert validated_settings_changes({"backlight": dict(BACKLIGHT)}) == {"backlight": BACKLIGHT}
    assert valid_backlight({**BACKLIGHT, "extra": 1}, complete=False) is False

    assert set(EVERY_DISPLAY_SETTING) == DISPLAY_SETTINGS_KEYS
    assert valid_device_settings(dict(EVERY_DISPLAY_SETTING), complete=False) is True
    validated = validated_settings_changes({"settings": dict(EVERY_DISPLAY_SETTING)})
    assert validated["settings"] == {
        **EVERY_DISPLAY_SETTING,
        "nightModeStart": "22:00:00",
        "nightModeEnd": "06:00:00",
    }
    assert valid_device_settings({**EVERY_DISPLAY_SETTING, "speaker": 50}, complete=False) is False


def test_complete_sections_require_every_known_key() -> None:
    assert valid_backlight(dict(BACKLIGHT), complete=True) is True
    for key in sorted(BACKLIGHT_KEYS):
        partial = {k: v for k, v in BACKLIGHT.items() if k != key}
        assert valid_backlight(partial, complete=True) is False, key

    complete = copy.deepcopy(settings_upload("00-000-000000")["settings"])
    assert set(complete) == DEVICE_SETTINGS_KEYS
    assert valid_device_settings(complete, complete=True) is True
    for key in sorted(DEVICE_SETTINGS_KEYS):
        partial = {k: v for k, v in complete.items() if k != key}
        assert valid_device_settings(partial, complete=True) is False, key


@pytest.mark.parametrize(
    "changes",
    [{}, {"humidity": 40}, {"temp": 21, "hold": True}, {"auto_temp_low": 20}],
)
def test_settings_command_rejects_empty_or_unknown_changes(changes: dict[str, Any]) -> None:
    with pytest.raises(ControlNotReadyError):
        validated_settings_changes(changes)


def test_settings_command_accepts_a_single_known_change() -> None:
    assert validated_settings_changes({"temp": 21}) == {"temp": 21.0}
    assert validated_settings_changes({"temp": 21, "mode_id": 1}) == {"temp": 21.0, "mode_id": 1}


@pytest.mark.parametrize(
    "changes",
    [{}, {"temp": 21}, {"auto_temp_low": 20, "mode_id": 2}],
)
def test_auto_command_rejects_empty_or_unknown_changes(changes: dict[str, Any]) -> None:
    with pytest.raises(ControlNotReadyError):
        validated_auto_changes(changes)


def test_auto_command_accepts_either_or_both_bounds() -> None:
    assert validated_auto_changes({"auto_temp_low": 20}) == {"auto_temp_low": 20.0}
    assert validated_auto_changes({"auto_temp_high": 24}) == {"auto_temp_high": 24.0}
    assert validated_auto_changes({"auto_temp_low": 20, "auto_temp_high": 24}) == {
        "auto_temp_low": 20.0,
        "auto_temp_high": 24.0,
    }


def _night_baseline(start: str, end: str, *, enabled: bool) -> dict[str, Any]:
    baseline: dict[str, Any] = settings_upload("00-000-000000")
    baseline["settings"].update(
        {"nightModeEnabled": enabled, "nightModeStart": start, "nightModeEnd": end}
    )
    return baseline


@pytest.mark.parametrize(
    "requested",
    [{"nightModeStart": "06:00:00"}, {"nightModeEnd": "22:00:00"}],
)
def test_editing_one_night_bound_onto_the_other_is_rejected_while_disabled(
    requested: dict[str, Any],
) -> None:
    baseline = _night_baseline("22:00:00", "06:00:00", enabled=False)
    with pytest.raises(ControlNotReadyError):
        expand_settings_changes(baseline, {"settings": requested})


@pytest.mark.parametrize(
    "requested",
    [{"nightModeStart": "21:00:00"}, {"nightModeEnd": "07:00:00"}],
)
def test_editing_one_night_bound_to_a_distinct_minute_is_accepted(
    requested: dict[str, Any],
) -> None:
    baseline = _night_baseline("22:00:00", "06:00:00", enabled=False)
    expanded = expand_settings_changes(baseline, {"settings": requested})
    assert expanded["settings"] == {**baseline["settings"], **requested}


def test_equal_night_times_block_only_writes_that_touch_or_enable_night_mode() -> None:
    unconfigured = _night_baseline("22:00:00", "22:00:00", enabled=False)
    expanded = expand_settings_changes(unconfigured, {"settings": {"brightness": 40}})
    assert expanded["settings"] == {**unconfigured["settings"], "brightness": 40}

    with pytest.raises(ControlNotReadyError):
        expand_settings_changes(unconfigured, {"settings": {"nightModeEnabled": True}})

    enabled = _night_baseline("22:00:00", "22:00:00", enabled=True)
    with pytest.raises(ControlNotReadyError):
        expand_settings_changes(enabled, {"settings": {"brightness": 40}})
