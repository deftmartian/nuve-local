"""Independent daily-weather projection tests."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from custom_components.nuve_local.weather import (
    build_forecast_payload,
    condition_weather,
    display_location_name,
    firmware_forecast_payload,
)

# 09:00 in Halifax: "today" is 2026-08-09 there.
NOW = datetime(2026, 8, 9, 12, tzinfo=UTC)
TODAY = "2026-08-09"
TOMORROW = "2026-08-10"


def _halifax_forecast(
    rows: list[Any], *, city_name: Any = "Amherst", **kwargs: Any
) -> dict[str, Any] | None:
    return build_forecast_payload(
        rows,
        temperature_unit="°C",
        time_zone="America/Halifax",
        city_name=city_name,
        country="CA",
        now=NOW,
        **kwargs,
    )


def test_display_location_removes_only_the_generic_forecast_suffix() -> None:
    assert display_location_name("Amherst Forecast") == "Amherst"
    assert display_location_name("  Coastal forecast  ") == "Coastal"
    assert display_location_name("Forecast House") == "Forecast House"
    # Casefolding "ﬆ" yields "st" (one char becomes two); the suffix check must
    # not slice the original by the casefolded length and cut the name short.
    assert display_location_name("XY forecaﬆ") == "XY forecaﬆ"
    assert display_location_name("XY FORECAST") == "XY"
    assert display_location_name(3) is None


def test_daily_forecast_is_converted_sorted_deduplicated_and_bounded() -> None:
    payload = build_forecast_payload(
        [
            {
                "datetime": "2026-08-10T04:00:00+00:00",
                "temperature": 68.0,
                "templow": 50.0,
                "humidity": 70,
                "condition": "partlycloudy",
            },
            {
                "datetime": "2026-08-10T12:00:00+00:00",
                "temperature": 86.0,
                "templow": 32.0,
                "condition": "sunny",
            },
            {
                "datetime": "2026-08-09",
                "temperature": 64.4,
                "templow": 48.2,
                "condition": "rainy",
                "is_daytime": False,
            },
            {
                "datetime": "2026-08-08",
                "temperature": 70.0,
                "templow": 50.0,
                "condition": "sunny",
            },
            {
                "datetime": "2026-08-11",
                "temperature": 40.0,
                "templow": 50.0,
                "condition": "sunny",
            },
            {
                "datetime": "2026-08-12",
                "temperature": 65.0,
                "templow": 50.0,
                "condition": "windy",
            },
        ],
        temperature_unit="°F",
        time_zone="America/Halifax",
        city_name="Amherst",
        country="CA",
        now=datetime(2026, 8, 9, 12, tzinfo=UTC),
    )

    assert payload == {
        "city": {"name": "Amherst", "country": "CA", "timezone": -10800},
        "list": [
            {
                "dt": 1786287600,
                "temp": {"day": 18.0, "min": 9.0, "max": 18.0},
                "weather": [{"icon": "10n", "description": "rain"}],
            },
            {
                "dt": 1786374000,
                "temp": {"day": 20.0, "min": 10.0, "max": 20.0},
                "humidity": 70.0,
                "weather": [{"icon": "02d", "description": "partly cloudy"}],
            },
            {
                "dt": 1786546800,
                "temp": {"day": 18.33, "min": 10.0, "max": 18.33},
                "weather": [{"icon": "50d", "description": "windy"}],
            },
        ],
    }


def test_every_standard_ha_condition_maps_to_an_existing_icon_family() -> None:
    conditions = {
        "clear-night": "01n",
        "cloudy": "04d",
        "exceptional": "50d",
        "fog": "50d",
        "hail": "13d",
        "lightning": "11d",
        "lightning-rainy": "11d",
        "partlycloudy": "02d",
        "pouring": "09d",
        "rainy": "10d",
        "snowy": "13d",
        "snowy-rainy": "13d",
        "sunny": "01d",
        "windy": "50d",
        "windy-variant": "04d",
    }
    for condition, icon in conditions.items():
        item = condition_weather(condition)
        assert item is not None and item["icon"] == icon, condition
    assert condition_weather("windy", False) == {"icon": "50n", "description": "windy"}
    assert condition_weather("not-a-condition") is None


def test_today_uses_current_observation_for_a_missing_elapsed_high() -> None:
    payload = build_forecast_payload(
        [
            {
                "datetime": "2026-08-09T19:00:00+00:00",
                "temperature": None,
                "templow": 21.0,
                "condition": "lightning-rainy",
            },
            {
                "datetime": "2026-08-10T19:00:00+00:00",
                "temperature": 27.0,
                "templow": 19.0,
                "condition": "sunny",
            },
        ],
        temperature_unit="°C",
        time_zone="America/Halifax",
        city_name="Amherst",
        country="CA",
        current_temperature_c=22.0,
        current_condition="partlycloudy",
        current_humidity=88,
        now=datetime(2026, 8, 9, 23, tzinfo=UTC),
    )

    assert payload is not None
    assert payload["list"][0] == {
        "dt": 1786287600,
        "temp": {"day": 22.0, "min": 21.0, "max": 22.0},
        "humidity": 88.0,
        "weather": [{"icon": "11d", "description": "thunderstorm with rain"}],
    }


def test_firmware_forecast_cards_project_high_before_low_without_mutating_cache() -> None:
    cached = {
        "list": [
            {"temp": {"day": 27.0, "min": 19.0, "max": 27.0}},
            {"temp": {"day": 24.0, "min": 17.0, "max": 24.0}},
        ]
    }

    projected = firmware_forecast_payload(cached)

    assert [row["temp"] for row in projected["list"]] == [
        {"day": 27.0, "min": 27.0, "max": 19.0},
        {"day": 24.0, "min": 24.0, "max": 17.0},
    ]
    assert cached["list"][0]["temp"] == {"day": 27.0, "min": 19.0, "max": 27.0}


def test_today_with_no_forecast_bounds_uses_the_current_observation_for_both() -> None:
    rows = [{"datetime": TODAY, "condition": "cloudy"}]

    payload = _halifax_forecast(rows, current_temperature_c=22.0)

    assert payload is not None
    assert [row["temp"] for row in payload["list"]] == [{"day": 22.0, "min": 22.0, "max": 22.0}]
    # Without a current observation there is nothing to stand in for either bound.
    assert _halifax_forecast(rows) is None
    # The observation never stands in for a later day's missing bounds.
    later = [{"datetime": TOMORROW, "condition": "cloudy"}]
    assert _halifax_forecast(later, current_temperature_c=22.0) is None


def test_forecast_row_accepts_equal_bounds_and_rejects_a_missing_one() -> None:
    payload = _halifax_forecast(
        [
            {"datetime": TOMORROW, "temperature": 15.0, "templow": 15.0, "condition": "fog"},
            {"datetime": "2026-08-11", "temperature": 15.0, "condition": "fog"},
            {"datetime": "2026-08-12", "templow": 15.0, "condition": "fog"},
        ]
    )

    assert payload is not None
    assert [row["temp"] for row in payload["list"]] == [{"day": 15.0, "min": 15.0, "max": 15.0}]


def test_current_humidity_fills_only_todays_missing_humidity() -> None:
    payload = _halifax_forecast(
        [
            {
                "datetime": TODAY,
                "temperature": 25.0,
                "templow": 15.0,
                "humidity": 55,
                "condition": "sunny",
            },
            {"datetime": TOMORROW, "temperature": 24.0, "templow": 14.0, "condition": "sunny"},
        ],
        current_humidity=88,
    )

    assert payload is not None
    today, tomorrow = payload["list"]
    # Today's own forecast humidity wins over the current observation...
    assert today["humidity"] == 55.0
    # ...and a later day's missing humidity is left missing, not borrowed.
    assert "humidity" not in tomorrow


def test_forecast_rows_without_a_date_string_are_skipped() -> None:
    bounds = {"temperature": 20.0, "templow": 10.0, "condition": "sunny"}
    payload = _halifax_forecast(
        [
            {"datetime": datetime(2026, 8, 10, 12, tzinfo=UTC), **bounds},
            {"datetime": "", **bounds},
            {"datetime": None, **bounds},
            {"datetime": "2026-08-11", **bounds, "temperature": 21.0},
        ]
    )

    assert payload is not None
    assert [row["temp"]["max"] for row in payload["list"]] == [21.0]


@pytest.mark.parametrize("city_name", ["", None])
def test_forecast_requires_a_nonempty_city_name(city_name: Any) -> None:
    rows = [{"datetime": TOMORROW, "temperature": 20.0, "templow": 10.0, "condition": "sunny"}]

    assert _halifax_forecast(rows, city_name="Amherst") is not None
    assert _halifax_forecast(rows, city_name=city_name) is None


@pytest.mark.parametrize(
    ("low", "high"),
    [
        ("10", 20.0),
        (True, 20.0),
        (float("-inf"), 20.0),
        (0.0, "20"),
        (0.0, True),
        (10.0, float("inf")),
        (27.0, 19.0),
    ],
)
def test_firmware_forecast_cards_leave_unusable_bounds_unswapped(low: Any, high: Any) -> None:
    cached = {"list": [{"temp": {"day": 20.0, "min": low, "max": high}}]}

    projected = firmware_forecast_payload(cached)

    assert projected["list"][0]["temp"] == {"day": 20.0, "min": low, "max": high}


def test_forecast_fails_closed_without_complete_supported_rows() -> None:
    assert (
        build_forecast_payload(
            [
                {
                    "datetime": "2026-08-10",
                    "temperature": 20.0,
                    "templow": 10.0,
                    "condition": "not-a-condition",
                }
            ],
            temperature_unit="°C",
            time_zone="America/Halifax",
            city_name="Amherst",
            country="CA",
            now=datetime(2026, 8, 9, 12, tzinfo=UTC),
        )
        is None
    )
    assert (
        build_forecast_payload(
            [],
            temperature_unit=None,
            time_zone="America/Halifax",
            city_name="Amherst",
            country="CA",
        )
        is None
    )
