"""Independent daily-weather projection tests."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from custom_components.nuve_local.weather import (
    build_forecast,
    build_forecast_payload,
    condition_weather,
    display_location_name,
    firmware_empty_forecast_payload,
    firmware_forecast_payload,
)

# 09:00 in Halifax: "today" is 2026-08-09 there.
NOW = datetime(2026, 8, 9, 12, tzinfo=UTC)
TODAY = "2026-08-09"
TOMORROW = "2026-08-10"
HALIFAX: dict[str, Any] = {
    "temperature_unit": "°C",
    "time_zone": "America/Halifax",
    "city_name": "Amherst",
    "country": "CA",
    "now": NOW,
}
# The device-confirmed (2026-12-13) row that returns one forecast slot to its
# unset card: no weekday, the clear-sky fallback icon and 0 / 0.
RESET_ROW = {
    "dt": 10_000_000_000_000_000,
    "temp": {"day": 0, "min": 0, "max": 0},
    "humidity": 0,
    "weather": [{"icon": "", "description": ""}],
}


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
            # A night low above the day high is a real forecast, kept as its envelope.
            {
                "dt": 1786460400,
                "temp": {"day": 10.0, "min": 4.44, "max": 10.0},
                "weather": [{"icon": "01d", "description": "clear sky"}],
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

    assert [row["temp"] for row in projected["list"][:2]] == [
        {"day": 27.0, "min": 27.0, "max": 19.0},
        {"day": 24.0, "min": 24.0, "max": 17.0},
    ]
    # The firmware never clears a slot it is not sent: pad with reset rows.
    assert projected["list"][2:] == [RESET_ROW] * 6
    assert cached["list"][0]["temp"] == {"day": 27.0, "min": 19.0, "max": 27.0}
    assert len(cached["list"]) == 2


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


def test_forecast_rows_keep_equal_bounds_and_a_single_forecast_bound() -> None:
    projection = build_forecast(
        [
            {"datetime": TOMORROW, "temperature": 15.0, "templow": 15.0, "condition": "fog"},
            {"datetime": "2026-08-11", "temperature": 16.0, "condition": "fog"},
            {"datetime": "2026-08-12", "templow": 14.0, "condition": "fog"},
            {"datetime": "2026-08-13", "condition": "fog"},
        ],
        **HALIFAX,
    )

    assert projection is not None
    # The firmware has no blank number, so a lone forecast bound is shown twice.
    assert [row["temp"] for row in projection.payload["list"]] == [
        {"day": 15.0, "min": 15.0, "max": 15.0},
        {"day": 16.0, "min": 16.0, "max": 16.0},
        {"day": 14.0, "min": 14.0, "max": 14.0},
    ]
    assert projection.provenance() == [
        {
            "date": TOMORROW,
            "low_source": "forecast_night",
            "high_source": "forecast_day",
            "single_bound": False,
        },
        {
            "date": "2026-08-11",
            "low_source": "forecast_day",
            "high_source": "forecast_day",
            "single_bound": True,
        },
        {
            "date": "2026-08-12",
            "low_source": "forecast_night",
            "high_source": "forecast_night",
            "single_bound": True,
        },
    ]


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


# A warm-front forecast issued at 16:00 local time and read at 21:30.
EC_NOW = datetime(2026, 12, 14, 1, 30, tzinfo=UTC)
EC_HALIFAX: dict[str, Any] = {**HALIFAX, "now": EC_NOW}
# HA's daily projection of it: a night-first today without a high, then each day
# paired with the night after it. The trailing day-only Saturday never arrives.
EC_DAILY = [
    {
        "datetime": "2026-12-13T20:00:00+00:00",
        "temperature": None,
        "templow": -2.0,
        "condition": "clear-night",
    },
    {
        "datetime": "2026-12-14T20:00:00+00:00",
        "temperature": 10.0,
        "templow": 11.0,
        "condition": "partlycloudy",
    },
    {
        "datetime": "2026-12-15T20:00:00+00:00",
        "temperature": 14.0,
        "templow": 13.0,
        "condition": "rainy",
    },
    {
        "datetime": "2026-12-16T20:00:00+00:00",
        "temperature": 14.0,
        "templow": 1.0,
        "condition": "rainy",
    },
    {
        "datetime": "2026-12-17T20:00:00+00:00",
        "temperature": 3.0,
        "templow": -3.0,
        "condition": "snowy",
    },
    {
        "datetime": "2026-12-18T20:00:00+00:00",
        "temperature": 2.0,
        "templow": -2.0,
        "condition": "snowy-rainy",
    },
]


def _period(stamp: str, is_daytime: Any, temperature: Any, condition: str = "cloudy", **extra: Any):
    return {
        "datetime": stamp,
        "is_daytime": is_daytime,
        "temperature": temperature,
        "condition": condition,
        **extra,
    }


def _bounds(projection: Any) -> list[tuple[str, float, float]]:
    assert projection is not None
    return [(day.date.isoformat(), day.low, day.high) for day in projection.days]


def test_warm_front_day_is_kept_and_served_as_its_envelope() -> None:
    projection = build_forecast(EC_DAILY, current_temperature_c=-1.0, **EC_HALIFAX)

    assert _bounds(projection) == [
        ("2026-12-13", -2.0, -1.0),
        ("2026-12-14", 10.0, 11.0),
        ("2026-12-15", 13.0, 14.0),
        ("2026-12-16", 1.0, 14.0),
        ("2026-12-17", -3.0, 3.0),
        ("2026-12-18", -2.0, 2.0),
    ]
    assert projection is not None
    monday = projection.provenance()[1]
    assert monday == {
        "date": "2026-12-14",
        "low_source": "forecast_day",
        "high_source": "forecast_night",
        "single_bound": False,
    }
    assert projection.provenance()[0]["high_source"] == "observation"

    cards = firmware_forecast_payload(projection.payload)["list"]
    # Six real days, high first, then reset rows for the unused slots.
    assert cards[1]["temp"] == {"day": 11.0, "min": 11.0, "max": 10.0}
    assert cards[6:] == [RESET_ROW, RESET_ROW]


@pytest.mark.parametrize(
    ("observed", "expected", "sources"),
    [
        (1.0, (-2.0, 1.0), ("forecast_night", "observation")),
        (-4.0, (-4.0, -2.0), ("observation", "forecast_night")),
        (-2.0, (-2.0, -2.0), ("forecast_night", "forecast_night")),
        (None, (-2.0, -2.0), ("forecast_night", "forecast_night")),
    ],
)
def test_tonight_only_today_takes_a_fresh_observation_as_its_other_bound(
    observed: float | None, expected: tuple[float, float], sources: tuple[str, str]
) -> None:
    projection = build_forecast(EC_DAILY[:1], current_temperature_c=observed, **EC_HALIFAX)

    assert projection is not None
    (today,) = projection.days
    assert (today.low, today.high) == expected
    assert (today.low_source, today.high_source) == sources
    assert today.single_bound is (sources[0] == sources[1])


def test_twice_daily_assembles_each_date_from_its_own_periods() -> None:
    periods = [_period("2026-12-13T20:00:00+00:00", False, -2.0, "clear-night")]
    for offset, (high, low) in enumerate([(10, 11), (14, 13), (14, 1), (3, -3), (2, -2)]):
        stamp = f"2026-12-{14 + offset}T20:00:00+00:00"
        periods += [_period(stamp, True, float(high)), _period(stamp, False, float(low))]
    periods.append(_period("2026-12-19T20:00:00+00:00", True, -1.0, "sunny"))

    projection = build_forecast(periods, forecast_type="twice_daily", **EC_HALIFAX)

    # Twice-daily recovers the trailing day that HA's daily pairing drops.
    assert _bounds(projection) == [
        ("2026-12-13", -2.0, -2.0),
        ("2026-12-14", 10.0, 11.0),
        ("2026-12-15", 13.0, 14.0),
        ("2026-12-16", 1.0, 14.0),
        ("2026-12-17", -3.0, 3.0),
        ("2026-12-18", -2.0, 2.0),
        ("2026-12-19", -1.0, -1.0),
    ]
    assert projection is not None
    assert projection.source_type == "twice_daily"
    assert projection.days[-1].single_bound
    assert projection.days[-1].weather == {"icon": "01d", "description": "clear sky"}


def test_twice_daily_morning_issue_keeps_nights_on_their_own_date() -> None:
    # Environment Canada stamps a day and its night with the same issue time;
    # at 05:00 a blanket before-06:00 rule would move every night back a day.
    periods = []
    for offset in range(6):
        stamp = f"2026-12-{14 + offset}T09:00:00+00:00"
        periods += [_period(stamp, True, 10.0 + offset), _period(stamp, False, float(offset))]
    periods.append(_period("2026-12-20T09:00:00+00:00", True, 3.0))

    projection = build_forecast(
        periods,
        forecast_type="twice_daily",
        **{**HALIFAX, "now": datetime(2026, 12, 14, 9, 30, tzinfo=UTC)},
    )

    assert _bounds(projection)[:2] == [("2026-12-14", 0.0, 10.0), ("2026-12-15", 1.0, 11.0)]
    assert projection is not None and projection.row_count == 7


def test_twice_daily_overnight_and_midnight_nights_belong_to_the_previous_date() -> None:
    periods = [
        # NWS-style "Overnight" began the previous evening, so it is yesterday's.
        _period("2026-12-14T01:00:00-04:00", False, 3.0),
        _period("2026-12-14T06:00:00-04:00", True, 8.0),
        _period("2026-12-15T00:00:00-04:00", False, 2.0),
        _period("2026-12-15T06:00:00-04:00", True, 9.0),
        # A final night stamped at midnight with no daytime period on its date.
        _period("2026-12-16T00:00:00-04:00", False, 4.0),
        # A date-only night has no time to judge, so it keeps its date.
        _period("2026-12-17", False, 5.0),
    ]

    projection = build_forecast(
        periods,
        forecast_type="twice_daily",
        **{**HALIFAX, "now": datetime(2026, 12, 14, 5, 30, tzinfo=UTC)},
    )

    assert _bounds(projection) == [
        ("2026-12-14", 2.0, 8.0),
        ("2026-12-15", 4.0, 9.0),
        ("2026-12-17", 5.0, 5.0),
    ]


def test_twice_daily_condition_and_humidity_prefer_the_daytime_period() -> None:
    periods = [
        _period("2026-12-14T12:00:00-04:00", True, 8.0, "sunny"),
        _period("2026-12-14T18:00:00-04:00", False, 1.0, "rainy", humidity=80),
        _period("2026-12-15T12:00:00-04:00", True, 9.0, "not-a-condition", humidity=50),
        _period("2026-12-15T18:00:00-04:00", False, 2.0, "rainy", humidity=80),
        # A night's templow wins over its temperature.
        _period("2026-12-16T18:00:00-04:00", False, 5.0, "rainy", templow=1.0),
        _period("2026-12-17T12:00:00-04:00", None, 7.0, "sunny"),
        _period("2026-12-17T12:00:00-04:00", "true", 7.0, "sunny"),
    ]

    projection = build_forecast(
        periods,
        forecast_type="twice_daily",
        **{**HALIFAX, "now": datetime(2026, 12, 14, 13, tzinfo=UTC)},
    )

    assert projection is not None
    assert [(day.weather["icon"], day.humidity) for day in projection.days] == [
        ("01d", 80.0),
        ("10n", 50.0),
        ("10n", None),
    ]
    assert _bounds(projection)[2] == ("2026-12-16", 1.0, 1.0)


def test_unknown_forecast_type_and_empty_periods_fail_closed() -> None:
    rows = [{"datetime": TOMORROW, "temperature": 20.0, "templow": 10.0, "condition": "sunny"}]

    assert build_forecast(rows, forecast_type="hourly", **HALIFAX) is None
    assert build_forecast(rows, forecast_type="twice_daily", **HALIFAX) is None


def test_reset_rows_cover_every_slot_and_are_independent_copies() -> None:
    empty = firmware_empty_forecast_payload()
    assert empty == {"list": [RESET_ROW] * 8}
    empty["list"][0]["temp"]["min"] = 99
    assert firmware_empty_forecast_payload()["list"][0] == RESET_ROW
    assert empty["list"][1] == RESET_ROW

    nine = {"list": [{"temp": {"day": 2.0, "min": 1.0, "max": 2.0}} for _ in range(9)]}
    cards = firmware_forecast_payload(nine)["list"]
    assert len(cards) == 8
    assert cards[6]["temp"] == {"day": 2.0, "min": 2.0, "max": 1.0}
    assert cards[7] == RESET_ROW
    assert firmware_forecast_payload({"list": None})["list"] == [RESET_ROW] * 8


def test_malformed_forecast_stamps_and_rows_are_skipped() -> None:
    good = {"temperature": 20.0, "templow": 10.0, "condition": "sunny"}
    rows = [
        "not-a-row",
        {"datetime": "2026-13-40", **good},
        {"datetime": "not a timestamp", **good},
        # A naive timestamp is read in the configured zone.
        {"datetime": "2026-08-11T12:00:00", **good},
    ]

    assert _bounds(build_forecast(rows, **HALIFAX)) == [("2026-08-11", 10.0, 20.0)]
    periods = ["not-a-period", _period("2026-13-40", True, 5.0), _period("2026-08-11", True, 5.0)]
    assert _bounds(build_forecast(periods, forecast_type="twice_daily", **HALIFAX)) == [
        ("2026-08-11", 5.0, 5.0)
    ]
    assert build_forecast(rows, **{**HALIFAX, "time_zone": "Not/AZone"}) is None
    cards = firmware_forecast_payload({"list": ["not-a-row", {"temp": None}]})["list"]
    assert cards[:2] == ["not-a-row", {"temp": None}]
    assert cards[2:] == [RESET_ROW] * 6


def test_twice_daily_unusable_period_does_not_hide_a_later_usable_one() -> None:
    periods = [
        _period("2026-08-10T12:00:00-03:00", True, None),
        _period("2026-08-10T13:00:00-03:00", True, 21.0, "sunny"),
        _period("2026-08-10T18:00:00-03:00", False, "cold"),
        _period("2026-08-10T19:00:00-03:00", False, None, templow=11.0),
    ]

    projection = build_forecast(periods, forecast_type="twice_daily", **HALIFAX)

    assert _bounds(projection) == [("2026-08-10", 11.0, 21.0)]
