"""Tests for exact Nuve JSON protocol parsing and rendering."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from custom_components.nuve_local.protocol import (
    NuveProtocolError,
    next_revision,
    normalize_night_mode_time,
    parse_auto_mode_baseline,
    parse_auto_mode_upload,
    parse_current_sensors_upload,
    parse_current_stages_upload,
    parse_device_settings_upload,
    parse_revision,
    parse_settings_upload,
    render_auto_mode_bootstrap_response,
    render_auto_mode_response,
    render_current_sensors_ack,
    render_device_settings_ack,
    render_monitor_reset_response,
    render_monitor_wake_response,
    render_revision_ack,
    render_settings_ack,
    render_settings_bootstrap_response,
    render_settings_response,
)
from tests.helpers import settings_upload as make_settings_upload

SERIAL = "00-000-000000"


def settings_upload() -> dict[str, object]:
    """Return a complete synthetic 1.5.7.4 settings upload."""
    return make_settings_upload(SERIAL)


def test_settings_upload_round_trip_uses_double_singular_get_shape() -> None:
    incoming = settings_upload()
    parsed = parse_settings_upload(incoming, serial=SERIAL)
    incoming["temp"] = 99

    response = render_settings_response(
        serial=SERIAL,
        revision="2026-08-09 03:45:01",
        settings=parsed,
        technician_url="https://contractor.invalid/preserved",
        temp_correction_version=2,
    )

    assert response["sn"] == SERIAL
    assert response["setting"]["last_update"] == "2026-08-09 03:45:01"
    assert response["temp"] == 21.5
    assert "zip" not in response["setting"]
    assert response["setting"]["backlight"]["on"] is True
    assert response["setting"]["brightness_mode"] is False
    assert response["setting"]["tempCorrectionVersion"] == 2
    assert response["vacation"]["is_enable"] is False
    assert "settings" not in response
    assert response["schedule"] == {}
    assert response["schedule2"] == {}
    assert response["messages"] == []
    assert response["qr_url"] == "https://contractor.invalid/preserved"
    assert render_settings_ack("2026-08-09 03:45:01") == {
        "setting": {"last_update": "2026-08-09 03:45:01"}
    }


def test_monitor_resync_responses_never_supply_desired_hvac_state() -> None:
    common = {
        "serial": SERIAL,
        "revision": "2026-08-10 13:00:00",
        "technician_url": "https://example.invalid",
        "messages": [],
    }
    reset = render_monitor_reset_response(**common)
    wake = render_monitor_wake_response(
        **common,
        command_time="2026-08-10 13:00:01",
    )

    forbidden = {"temp", "mode_id", "fan", "system", "schedule", "schedule2"}
    for response in (reset, wake):
        assert response["hold"] is False
        assert response["hold_period"] == {}
        assert not forbidden.intersection(response)
        assert response["qr_url"] == "https://example.invalid"
    assert reset["setting"] == {"last_update": "2026-08-10 13:00:00"}
    assert wake["setting"] == {
        "last_update": "2026-08-10 13:00:00",
        "command": "push_live_data",
        "command_time": "2026-08-10 13:00:01",
    }


def test_settings_upload_rejects_wrong_serial_missing_state_and_bad_types() -> None:
    wrong = settings_upload()
    wrong["sn"] = "wrong"
    with pytest.raises(NuveProtocolError, match="serial"):
        parse_settings_upload(wrong, serial=SERIAL)

    missing = settings_upload()
    del missing["system"]
    with pytest.raises(NuveProtocolError, match="system"):
        parse_settings_upload(missing, serial=SERIAL)

    bad = settings_upload()
    bad["mode_id"] = True
    with pytest.raises(NuveProtocolError, match="mode_id"):
        parse_settings_upload(bad, serial=SERIAL)

    bad_air_quality = settings_upload()
    bad_air_quality["co2_id"] = 0
    with pytest.raises(NuveProtocolError, match="co2_id"):
        parse_settings_upload(bad_air_quality, serial=SERIAL)

    subminute_night_mode = settings_upload()
    subminute_night_mode["settings"]["nightModeStart"] = "22:00:01"
    with pytest.raises(NuveProtocolError, match="HH:MM"):
        parse_settings_upload(subminute_night_mode, serial=SERIAL)

    incomplete_system = settings_upload()
    del incomplete_system["system"]["heat_min_on_time"]
    with pytest.raises(NuveProtocolError, match="HVAC system"):
        parse_settings_upload(incomplete_system, serial=SERIAL)

    wrong_system_serial = settings_upload()
    wrong_system_serial["system"]["sn"] = "wrong"
    with pytest.raises(NuveProtocolError, match="system serial"):
        parse_settings_upload(wrong_system_serial, serial=SERIAL)

    invalid_manual_heat = settings_upload()
    invalid_manual_heat["system"]["dualFuelManualHeating"] = True
    with pytest.raises(NuveProtocolError, match="dualFuelManualHeating"):
        parse_settings_upload(invalid_manual_heat, serial=SERIAL)

    with pytest.raises(NuveProtocolError, match="co2_id"):
        parse_current_sensors_upload({"current_humidity": 40, "current_temp": 21, "co2_id": 0})


def test_current_sensor_ack_stringifies_native_double_fields() -> None:
    assert render_current_sensors_ack(
        {"current_humidity": "61.9688", "current_temp": 23, "co2_id": 1}
    ) == {
        "current_humidity": "61.9688",
        "current_temp": "23",
        "co2_id": 1,
    }

    assert (
        parse_current_stages_upload(
            {
                "current_fan_status": 1,
                "current_heating_stage": 0,
                "current_cooling_stage": 0,
            }
        )["current_fan_status"]
        == 1
    )
    with pytest.raises(NuveProtocolError, match="current_fan_status"):
        parse_current_stages_upload(
            {
                "current_fan_status": True,
                "current_heating_stage": 0,
                "current_cooling_stage": 0,
            }
        )

    converted_target = settings_upload()
    converted_target["temp"] = 21.914333181193637
    assert parse_settings_upload(converted_target, serial=SERIAL)["temp"] == pytest.approx(
        21.914333181193637
    )

    converted_vacation_target = settings_upload()
    converted_vacation_target["temp"] = 32.2222222222
    assert parse_settings_upload(converted_vacation_target, serial=SERIAL)["temp"] == pytest.approx(
        32.2222222222
    )

    raw_dissipation = settings_upload()
    raw_dissipation["system"]["heat_dissipation_time"] = 0.3
    assert parse_settings_upload(raw_dissipation, serial=SERIAL)["system"][
        "heat_dissipation_time"
    ] == pytest.approx(0.3)

    invalid_default_heat = settings_upload()
    invalid_default_heat["system"]["dualFuelHeatingModeDefault"] = 3
    with pytest.raises(NuveProtocolError, match="dualFuelHeatingModeDefault"):
        parse_settings_upload(invalid_default_heat, serial=SERIAL)

    out_of_range_target = settings_upload()
    out_of_range_target["temp"] = 35.1
    with pytest.raises(NuveProtocolError, match="supported range"):
        parse_settings_upload(out_of_range_target, serial=SERIAL)

    invalid_aux_delay = settings_upload()
    invalid_aux_delay["system"]["turnAuxOnUnreaching"] = 20
    with pytest.raises(NuveProtocolError, match="supported values"):
        parse_settings_upload(invalid_aux_delay, serial=SERIAL)

    invalid_correction = settings_upload()
    invalid_correction["system"]["tempCorrection"] = 5
    with pytest.raises(NuveProtocolError, match="supported range"):
        parse_settings_upload(invalid_correction, serial=SERIAL)

    fahrenheit_derived = settings_upload()
    fahrenheit_derived["system"].update(
        {
            "dualFuelThreshold": 18.3333333333,
            "aux_lockout_threshold": 26.6666666667,
            "heat_deadband": 0.5555555556,
            "cool_deadband": 2.2222222222,
        }
    )
    fahrenheit_derived["vacation"].update(
        {"min_temp": 3.888888888888889, "max_temp": 32.2222222222}
    )
    parsed_fahrenheit = parse_settings_upload(fahrenheit_derived, serial=SERIAL)
    assert parsed_fahrenheit["vacation"]["max_temp"] == pytest.approx(32.2222222222)
    assert parsed_fahrenheit["vacation"]["min_temp"] == pytest.approx(3.888888888888889)


def test_auto_mode_upload_and_get_have_distinct_shapes() -> None:
    incoming = {
        "auto_temp_low": 19.5,
        "auto_temp_high": 23.5,
        "is_active": True,
        "mode": "auto",
    }
    parsed = parse_auto_mode_upload(incoming, serial=SERIAL)
    response = render_auto_mode_response(revision="2026-08-09 03:45:01", settings=parsed)

    assert response == {
        "last_update": "2026-08-09 03:45:01",
        "auto_temp_low": 19.5,
        "auto_temp_high": 23.5,
    }
    assert parse_auto_mode_baseline(response) == {
        "auto_temp_low": 19.5,
        "auto_temp_high": 23.5,
    }

    assert parse_auto_mode_baseline({"auto_temp_low": 4.0, "auto_temp_high": 32.0}) == {
        "auto_temp_low": 4.0,
        "auto_temp_high": 32.0,
    }

    converted = parse_auto_mode_upload(
        {
            "auto_temp_low": 19.4444444444,
            "auto_temp_high": 23.3333333333,
            "is_active": True,
            "mode": "auto",
        },
        serial=SERIAL,
    )
    assert converted["auto_temp_low"] == pytest.approx(19.4444444444)
    assert converted["auto_temp_high"] == pytest.approx(23.3333333333)


def test_bootstrap_responses_are_minimal_and_do_not_contain_hvac_values() -> None:
    revision = "2026-08-09 03:45:01"

    technician_url = "https://contractor.invalid/preserved"
    settings = render_settings_bootstrap_response(
        serial=SERIAL,
        revision=revision,
        technician_url=technician_url,
    )
    auto = render_auto_mode_bootstrap_response(revision=revision)

    assert settings == {
        "sn": SERIAL,
        "hold": False,
        "hold_period": {},
        "setting": {"last_update": revision},
        "qr_url": technician_url,
        "messages": [],
    }
    assert not {
        "temp",
        "humidity",
        "mode_id",
        "fan",
        "system",
        "schedule",
        "schedule2",
    }.intersection(settings)
    assert auto == {
        "last_update": revision,
        "auto_temp_low": {},
        "auto_temp_high": {},
    }


def test_revision_is_utc_second_resolution_and_strictly_increasing() -> None:
    assert (
        next_revision(
            "2026-08-09 03:45:01",
            now=datetime(2026, 8, 9, 3, 45, 1, 900000, tzinfo=UTC),
        )
        == "2026-08-09 03:45:02"
    )

    with pytest.raises(NuveProtocolError, match="last_update"):
        next_revision(
            "2026-08-09T03:45:01Z",
            now=datetime(2026, 8, 9, 3, 45, 2, tzinfo=UTC),
        )


@pytest.mark.parametrize("value", ["22:30", "07:05:00"])
def test_night_mode_time_accepts_firmware_minutes(value: str) -> None:
    assert normalize_night_mode_time(value, name="t") == value[:5]


@pytest.mark.parametrize("value", ["0\u0667:30", "24:00", "7:30", "07:30:01", "07:30\n"])
def test_night_mode_time_rejects_non_ascii_and_malformed_values(value: str) -> None:
    with pytest.raises(NuveProtocolError):
        normalize_night_mode_time(value, name="t")


def _preferences() -> dict[str, object]:
    return dict(settings_upload()["settings"])  # type: ignore[arg-type]


def _backlight() -> dict[str, object]:
    return dict(settings_upload()["backlight"])  # type: ignore[arg-type]


def test_device_settings_upload_accepts_flat_wrapped_serial_and_backlight_forms() -> None:
    flat = parse_device_settings_upload(_preferences(), serial=SERIAL)
    assert flat == _preferences()

    with_serial_and_backlight = parse_device_settings_upload(
        {"sn": SERIAL, **_preferences(), "backlight": _backlight()}, serial=SERIAL
    )
    assert with_serial_and_backlight == {
        **_preferences(),
        "backlight": _backlight(),
        "sn": SERIAL,
    }

    wrapped = parse_device_settings_upload(
        {"sn": SERIAL, "settings": _preferences(), "backlight": _backlight()}, serial=SERIAL
    )
    assert wrapped == with_serial_and_backlight


@pytest.mark.parametrize(
    "body",
    [
        {"sn": "00-000-000001", **_preferences()},
        {**_preferences(), "backlight": {**_backlight(), "hue": 2}},
        {**_preferences(), "backlight": {"on": True}},
        {**_preferences(), "backlight": []},
        {"settings": _preferences(), "brightness": 50},
        {"settings": {**_preferences(), "brightness": 101}},
        {k: v for k, v in _preferences().items() if k != "speaker"},
    ],
)
def test_device_settings_upload_rejects_mismatched_or_incomplete_bodies(
    body: dict[str, object],
) -> None:
    with pytest.raises(NuveProtocolError):
        parse_device_settings_upload(body, serial=SERIAL)


def test_device_settings_ack_carries_revision_for_either_firmware_reader() -> None:
    revision = "2026-08-09 06:00:00"
    assert render_device_settings_ack(revision) == {
        "last_update": revision,
        "setting": {"last_update": revision},
    }
    assert render_revision_ack(revision) == {"last_update": revision}


def _auto_upload(**changes: object) -> dict[str, object]:
    return {
        "auto_temp_low": 19.0,
        "auto_temp_high": 23.0,
        "is_active": True,
        "mode": "auto",
        **changes,
    }


@pytest.mark.parametrize("flag", [True, False])
def test_booleans_are_not_accepted_as_json_numbers(flag: bool) -> None:
    humidity = settings_upload()
    humidity["humidity"] = flag
    with pytest.raises(NuveProtocolError, match="humidity must be numeric"):
        parse_settings_upload(humidity, serial=SERIAL)

    hue = settings_upload()
    hue["backlight"]["hue"] = flag
    with pytest.raises(NuveProtocolError, match=r"backlight\.hue must be numeric"):
        parse_settings_upload(hue, serial=SERIAL)

    with pytest.raises(NuveProtocolError, match="current_humidity must be numeric"):
        parse_current_sensors_upload({"current_humidity": flag, "current_temp": 21, "co2_id": 1})


def _nested_to_depth(depth: int) -> object:
    """Return a value whose innermost scalar sits ``depth`` levels below the root object."""

    value: object = 0
    for _ in range(depth - 1):
        value = [value]
    return value


def test_json_nesting_is_accepted_to_depth_twenty_and_rejected_at_twenty_one() -> None:
    # The root object is depth 0, so each of its members is depth 1.
    deepest_allowed = _auto_upload(extra=_nested_to_depth(20))
    assert parse_auto_mode_upload(deepest_allowed, serial=SERIAL) == deepest_allowed

    with pytest.raises(NuveProtocolError, match="nested too deeply"):
        parse_auto_mode_upload(_auto_upload(extra=_nested_to_depth(21)), serial=SERIAL)


_SENSOR = {"name": "Hall", "location": "Office", "type": "OnBoard", "uid": "sensor-1"}


def test_sensor_entries_require_exactly_the_firmware_keys() -> None:
    exact = settings_upload()
    exact["sensors"] = [dict(_SENSOR)]
    assert parse_settings_upload(exact, serial=SERIAL)["sensors"] == [_SENSOR]

    for sensor in (
        {key: value for key, value in _SENSOR.items() if key != "uid"},
        {**_SENSOR, "battery": 90},
    ):
        upload = settings_upload()
        upload["sensors"] = [sensor]
        with pytest.raises(NuveProtocolError, match=r"sensors\[0\] has an unexpected shape"):
            parse_settings_upload(upload, serial=SERIAL)


def test_vacation_temperature_range_must_be_strictly_increasing() -> None:
    equal = settings_upload()
    equal["vacation"].update({"min_temp": 20.0, "max_temp": 20.0})
    with pytest.raises(NuveProtocolError, match="vacation temperature range"):
        parse_settings_upload(equal, serial=SERIAL)

    increasing = settings_upload()
    increasing["vacation"].update({"min_temp": 20.0, "max_temp": 20.5})
    assert parse_settings_upload(increasing, serial=SERIAL)["vacation"]["max_temp"] == 20.5


@pytest.mark.parametrize("flag", [True, False])
@pytest.mark.parametrize("key", ["mode", "workingPerHour"])
def test_fan_fields_reject_booleans(key: str, flag: bool) -> None:
    upload = settings_upload()
    upload["fan"][key] = flag
    with pytest.raises(NuveProtocolError, match=f"fan.{key} is invalid"):
        parse_settings_upload(upload, serial=SERIAL)


def test_auto_range_rejects_equal_bounds_and_accepts_a_half_degree_gap() -> None:
    for low, high in ((21.0, 21.0), (21.5, 21.0)):
        with pytest.raises(NuveProtocolError, match="below high temperature"):
            parse_auto_mode_upload(
                _auto_upload(auto_temp_low=low, auto_temp_high=high), serial=SERIAL
            )
        with pytest.raises(NuveProtocolError, match="below high temperature"):
            parse_auto_mode_baseline({"auto_temp_low": low, "auto_temp_high": high})

    narrow = _auto_upload(auto_temp_low=21.0, auto_temp_high=21.5)
    assert parse_auto_mode_upload(narrow, serial=SERIAL) == narrow
    assert parse_auto_mode_baseline(narrow) == {"auto_temp_low": 21.0, "auto_temp_high": 21.5}


def test_auto_mode_upload_serial_is_optional_but_must_match_when_present() -> None:
    matching = _auto_upload(sn=SERIAL)
    assert parse_auto_mode_upload(matching, serial=SERIAL) == matching
    assert parse_auto_mode_upload(_auto_upload(), serial=SERIAL) == _auto_upload()

    with pytest.raises(NuveProtocolError, match="auto-mode upload serial does not match"):
        parse_auto_mode_upload(_auto_upload(sn="00-000-000001"), serial=SERIAL)


@pytest.mark.parametrize(
    "mode", ["cooling", "heating", "auto", "vacation", "off", "emergency_heat"]
)
def test_auto_mode_upload_accepts_every_firmware_mode(mode: str) -> None:
    assert parse_auto_mode_upload(_auto_upload(mode=mode), serial=SERIAL)["mode"] == mode


@pytest.mark.parametrize("mode", ["dry", "Auto", "", 1, None, ["auto"], {"auto": True}])
def test_auto_mode_upload_rejects_unknown_or_non_string_modes(mode: object) -> None:
    with pytest.raises(NuveProtocolError, match="auto-mode mode is invalid"):
        parse_auto_mode_upload(_auto_upload(mode=mode), serial=SERIAL)


def _stages(**changes: object) -> dict[str, object]:
    return {
        "current_fan_status": 0,
        "current_heating_stage": 0,
        "current_cooling_stage": 0,
        **changes,
    }


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("current_heating_stage", True),
        ("current_heating_stage", False),
        ("current_heating_stage", 4),
        ("current_heating_stage", -1),
        ("current_cooling_stage", True),
        ("current_cooling_stage", False),
        ("current_cooling_stage", 3),
        ("current_cooling_stage", -1),
    ],
)
def test_current_stages_reject_booleans_and_out_of_range_stages(key: str, value: object) -> None:
    with pytest.raises(NuveProtocolError, match=f"{key} is invalid"):
        parse_current_stages_upload(_stages(**{key: value}))


def test_current_stages_accept_the_highest_firmware_stage() -> None:
    body = _stages(current_heating_stage=3, current_cooling_stage=2)
    assert parse_current_stages_upload(body) == body


def test_revision_parser_accepts_the_exact_zero_padded_utc_form() -> None:
    assert parse_revision("2026-08-09 03:45:01") == datetime(2026, 8, 9, 3, 45, 1, tzinfo=UTC)


@pytest.mark.parametrize(
    "value",
    [
        None,
        20260809034501,
        b"2026-08-09 03:45:01",
        "2026-8-9 03:45:01",
        "2026-08-09 3:45:01",
        "2026-08-09T03:45:01",
        "2026-02-30 00:00:00",
    ],
)
def test_revision_parser_rejects_non_strings_and_non_canonical_forms(value: object) -> None:
    with pytest.raises(NuveProtocolError, match="last_update is invalid"):
        parse_revision(value)  # type: ignore[arg-type]
