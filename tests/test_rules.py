"""Tests for the pure value, revision and clock-domain rules."""

from __future__ import annotations

import copy
import struct
from datetime import UTC, datetime, timedelta

import pytest

from custom_components.nuve_local.const import MIN_DEVICE_TEMPERATURE
from custom_components.nuve_local.protocol import (
    NuveProtocolError,
    parse_auto_mode_baseline,
    parse_revision,
)
from custom_components.nuve_local.runtime import rules
from custom_components.nuve_local.runtime.rules import (
    current_monitor_sample_time,
    monitor_observed_at,
    unsent_delivery_horizon,
    valid_auto_pair,
    values_equivalent,
    values_match,
)


def _float32(value: float) -> float:
    return struct.unpack("<f", struct.pack("<f", value))[0]


def test_values_match_tolerates_fahrenheit_float32_round_trip() -> None:
    fahrenheit_74 = (74 - 32) * 5 / 9
    assert _float32(fahrenheit_74) != fahrenheit_74
    assert values_match({"temp": fahrenheit_74}, {"temp": _float32(fahrenheit_74)})
    assert not values_match({"temp": 22.0}, {"temp": 22.5})
    assert not values_match({"temp": 22.0}, {"temp": "22.0"})
    assert not values_match({"temp": 22.0}, {"temp": True})
    assert not values_match({"temp": 22.0}, {})


def test_values_match_recurses_into_nested_sections() -> None:
    desired = {"backlight": {"on": True, "hue": 0.3333333333, "value": 1.0, "shadeIndex": 5}}
    actual = {"backlight": {"on": True, "hue": _float32(1 / 3), "value": 1, "shadeIndex": 5}}
    assert values_match(desired, actual)
    assert not values_match(desired, {"backlight": {**actual["backlight"], "on": False}})
    assert not values_match(desired, {"backlight": None})
    # Desired keys must be present; extra device keys in actual are allowed.
    assert values_match({"fan": {"mode": 1}}, {"fan": {"mode": 1, "workingPerHour": 30}})


def test_values_match_keeps_coarse_tolerance_only_for_monitor_float_fields() -> None:
    # Monitor float32 temperature/humidity fields keep the 0.02 tolerance.
    for key in ("temp", "humidity", "auto_temp_low", "auto_temp_high"):
        assert values_match({key: 22.0}, {key: 22.015})
    # A one-step HA brightness change (128 -> 129 of 255) is a real change.
    assert not values_match(
        {"backlight": {"value": 129 / 255}}, {"backlight": {"value": 128 / 255}}
    )
    # A 2 degree hue change (180 -> 182 degrees) is a real change.
    assert not values_match({"backlight": {"hue": 182 / 360}}, {"backlight": {"hue": 180 / 360}})
    # 0.50 must never falsely confirm a requested 0.515.
    assert not values_match({"backlight": {"value": 0.515}}, {"backlight": {"value": 0.50}})
    assert not values_equivalent({"backlight": {"value": 0.515}}, {"backlight": {"value": 0.50}})
    # Nested values whose key happens to be "temp" are not monitor fields either.
    assert not values_match({"vacation": {"temp": 22.0}}, {"vacation": {"temp": 22.01}})
    # Non-monitor top-level numbers compare at representation precision too.
    assert not values_match({"co2_id": 1.0}, {"co2_id": 1.01})


def test_changed_fields_keeps_small_backlight_changes() -> None:
    baseline = {"backlight": {"on": True, "hue": 0.5, "value": 128 / 255, "shadeIndex": 5}}
    brighter = {"backlight": {**baseline["backlight"], "value": 129 / 255}}
    assert rules.changed_fields(brighter, baseline) == brighter
    hue = {"backlight": {**baseline["backlight"], "hue": 182 / 360}}
    assert rules.changed_fields(hue, baseline) == hue
    assert rules.changed_fields(copy.deepcopy(baseline), baseline) == {}


def test_values_match_compares_minute_times_by_identity() -> None:
    assert values_match({"settings": {"t": "22:00"}}, {"settings": {"t": "22:00:00"}})
    assert values_match({"settings": {"t": "22:00:00"}}, {"settings": {"t": "22:00"}})
    assert not values_match({"settings": {"t": "22:00"}}, {"settings": {"t": "22:01:00"}})
    # Seconds other than :00 are not minute identities and compare exactly.
    assert not values_match({"t": "22:00"}, {"t": "22:00:30"})
    assert values_match({"tz": "Etc/UTC"}, {"tz": "Etc/UTC"})


def test_values_equivalent_requires_identical_keys_and_lists() -> None:
    assert values_equivalent({"a": {"b": 1.0}}, {"a": {"b": _float32(1.0)}})
    assert not values_equivalent({"a": 1}, {"a": 1, "b": 2})
    assert values_equivalent([1, {"x": "22:00"}], [1.0, {"x": "22:00:00"}])
    assert not values_equivalent([1, 2], [1])
    assert not values_equivalent([1], (1,))
    assert values_equivalent(None, None)
    assert not values_equivalent(None, 0)


def test_39_fahrenheit_auto_floor_survives_float32_round_trip() -> None:
    exact = (39 - 32) * 5 / 9
    as_float32 = _float32(exact)
    assert as_float32 < exact
    assert as_float32 >= MIN_DEVICE_TEMPERATURE
    assert valid_auto_pair(as_float32, 20.0)
    assert parse_auto_mode_baseline({"auto_temp_low": 3.8888888, "auto_temp_high": 20.0})
    # Materially below the firmware floor still fails closed.
    assert not valid_auto_pair(3.88, 20.0)
    with pytest.raises(NuveProtocolError):
        parse_auto_mode_baseline({"auto_temp_low": 3.88, "auto_temp_high": 20.0})


def test_same_second_monitor_sample_is_accepted_but_older_is_rejected() -> None:
    second = datetime(2026, 8, 9, 6, 0, tzinfo=UTC)
    received = second + timedelta(milliseconds=400)
    assert current_monitor_sample_time(second, received, second) == second
    assert current_monitor_sample_time(second, received, second + timedelta(seconds=1)) is None


def test_monitor_observation_is_projected_onto_the_server_clock() -> None:
    received = datetime(2026, 8, 9, 6, 0, tzinfo=UTC)
    ahead = received + timedelta(seconds=20)
    behind = received - timedelta(seconds=5)
    assert monitor_observed_at(ahead, received) == received
    assert monitor_observed_at(behind, received) == behind


def test_unsent_delivery_horizon_covers_the_device_request_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    journaled = datetime(2026, 8, 9, 6, 0, tzinfo=UTC)
    assert unsent_delivery_horizon(journaled) == journaled + timedelta(seconds=20)
    monkeypatch.setattr(rules, "DEVICE_HTTP_TIMEOUT_SECONDS", 1)
    assert unsent_delivery_horizon(journaled) == journaled + timedelta(seconds=1)


@pytest.mark.parametrize(
    "value",
    [
        "2026-8-9 06:00:00",
        "2026-08-09 6:00:00",
        "2026-08-09T06:00:00",
        "2026-08-09 06:00:00 ",
        " 2026-08-09 06:00:00",
        "2026-08-09 06:00",
        "2026-13-09 06:00:00",
        # Full-width digits match ``\d`` but are not firmware revision digits.
        "".join(chr(0xFF10 + int(digit)) for digit in "2026") + "-08-09 06:00:00",
        None,
        20260809,
    ],
)
def test_parse_revision_requires_zero_padded_firmware_form(value: object) -> None:
    with pytest.raises(NuveProtocolError):
        parse_revision(value)  # type: ignore[arg-type]


def test_zero_padded_revisions_sort_chronologically() -> None:
    assert parse_revision("2026-08-09 06:00:00") == datetime(2026, 8, 9, 6, tzinfo=UTC)
    assert max("2026-08-09 06:00:00", "2026-10-01 00:00:00") == "2026-10-01 00:00:00"
