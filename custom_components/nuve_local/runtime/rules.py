"""Pure value, revision and monitor-freshness rules used by the runtime.

Every read of the monitor clock-skew and age bounds goes through this module,
so it is the single place tests patch ``MONITOR_FUTURE_SKEW_SECONDS``.
"""

from __future__ import annotations

import copy
import math
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from ..const import (
    DEVICE_HTTP_TIMEOUT_SECONDS,
    MAX_DEVICE_TEMPERATURE,
    MIN_DEVICE_TEMPERATURE,
    MONITOR_FUTURE_SKEW_SECONDS,
    MONITOR_MAX_AGE_SECONDS,
)
from ..models import NuveSystemType

ACTIVE_SCHEDULE_TYPES = frozenset({0, 1, 2, 3, 8})
NO_SCHEDULE_TYPE = 9

SYSTEM_TYPE_NAMES = {
    NuveSystemType.TRADITIONAL: "traditional",
    NuveSystemType.HEAT_PUMP: "heat_pump",
    NuveSystemType.COOLING_ONLY: "cooling",
    NuveSystemType.HEATING_ONLY: "heating",
    NuveSystemType.DUAL_FUEL_HEATING: "dual_fuel_heating",
}


_MINUTE_TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9](?::00)?")
_MISSING = object()

# Top-level temperature/humidity fields that monitor telemetry also reports as
# protobuf float32. Only these are compared with the coarse 0.02 tolerance.
MONITOR_FLOAT_FIELDS = frozenset({"temp", "humidity", "auto_temp_low", "auto_temp_high"})
MONITOR_FLOAT_TOLERANCE = 0.02
# Every other number (nested backlight hue/value, device settings, system
# values) only ever round-trips through JSON float64 or a float32 of the same
# value, so it must match to representation precision. A one-step HA brightness
# change (128 -> 129 of 255) differs by about 0.004 and must not be absorbed.
REPRESENTATION_TOLERANCE = 1e-6


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _field_tolerance(key: str) -> float:
    return MONITOR_FLOAT_TOLERANCE if key in MONITOR_FLOAT_FIELDS else REPRESENTATION_TOLERANCE


def _value_matches(desired: Any, actual: Any, *, exact_keys: bool, tolerance: float) -> bool:
    """Compare one JSON value with float tolerance and minute-time identity."""

    if _is_number(desired):
        return _is_number(actual) and math.isclose(float(actual), float(desired), abs_tol=tolerance)
    if isinstance(desired, dict):
        return _dict_matches(desired, actual, exact_keys=exact_keys, top_level=False)
    if isinstance(desired, list):
        return (
            isinstance(actual, list)
            and len(actual) == len(desired)
            and all(
                _value_matches(item, other, exact_keys=True, tolerance=REPRESENTATION_TOLERANCE)
                for item, other in zip(desired, actual, strict=True)
            )
        )
    if (
        isinstance(desired, str)
        and isinstance(actual, str)
        and _MINUTE_TIME.fullmatch(desired)
        and _MINUTE_TIME.fullmatch(actual)
    ):
        # Night-mode times are minute values; uploads use HH:MM:00.
        return desired[:5] == actual[:5]
    return type(desired) is type(actual) and desired == actual


def _dict_matches(
    desired: dict[str, Any], actual: Any, *, exact_keys: bool, top_level: bool
) -> bool:
    """Compare objects; only top-level monitor float fields use the coarse tolerance."""

    if not isinstance(actual, dict):
        return False
    if exact_keys and set(desired) != set(actual):
        return False
    return all(
        _value_matches(
            value,
            actual.get(key, _MISSING),
            exact_keys=exact_keys,
            tolerance=_field_tolerance(key) if top_level else REPRESENTATION_TOLERANCE,
        )
        for key, value in desired.items()
    )


def values_match(desired: dict[str, Any], actual: dict[str, Any]) -> bool:
    """Return whether every desired value is present and numerically equal.

    ``temp``, ``humidity`` and the Auto bounds tolerate 0.02: firmware monitor
    telemetry is protobuf float32 while uploads and HA commands are float64,
    and Fahrenheit conversions differ in the 7th digit. Every other number,
    including nested ``backlight``/``settings`` values, must match to
    representation precision; nested desired keys must all be present.
    """

    return _dict_matches(desired, actual, exact_keys=False, top_level=True)


def values_equivalent(first: Any, second: Any) -> bool:
    """Return whether two JSON trees have identical keys and tolerant-equal values."""

    if isinstance(first, dict):
        return _dict_matches(first, second, exact_keys=True, top_level=True)
    return _value_matches(first, second, exact_keys=True, tolerance=REPRESENTATION_TOLERANCE)


def changed_fields(desired: dict[str, Any], baseline: dict[str, Any]) -> dict[str, Any]:
    """Return only the desired fields that differ from the baseline."""

    return {
        key: copy.deepcopy(value)
        for key, value in desired.items()
        if not values_match({key: value}, baseline)
    }


def command_payload(baseline: dict[str, Any], changes: dict[str, Any]) -> dict[str, Any]:
    """Return a whole-snapshot command body with the changes applied."""

    payload = copy.deepcopy(baseline)
    payload.update(copy.deepcopy(changes))
    return payload


def latest_revision(first: str | None, second: str | None) -> str | None:
    """Return the later of two sortable revision strings."""

    if first is None:
        return second
    if second is None:
        return first
    return max(first, second)


def valid_auto_pair(low: Any, high: Any) -> bool:
    """Return whether two Auto bounds are finite, in range and ordered."""

    values = (low, high)
    return all(
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
        and MIN_DEVICE_TEMPERATURE <= float(value) <= MAX_DEVICE_TEMPERATURE
        for value in values
    ) and float(low) < float(high)


def valid_humidity(value: Any) -> bool:
    """Return whether a value is a finite relative humidity percentage."""

    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
        and 0 <= float(value) <= 100
    )


def monitor_is_fresh(
    last_upload: datetime | None, sample_time: datetime | None, records_received: int
) -> bool:
    """Return whether telemetry was received recently enough to expose as live."""

    if last_upload is None or sample_time is None or records_received < 1:
        return False
    now = datetime.now(UTC)
    upload_age = (now - last_upload).total_seconds()
    sample_age = (now - sample_time).total_seconds()
    return (
        0 <= upload_age <= MONITOR_MAX_AGE_SECONDS
        and -MONITOR_FUTURE_SKEW_SECONDS <= sample_age <= MONITOR_MAX_AGE_SECONDS
    )


def monitor_gap_expired(previous_upload: datetime | None, received_at: datetime) -> bool:
    """Return whether a telemetry gap is long enough to expire monitor authority."""

    return previous_upload is not None and received_at - previous_upload > timedelta(
        seconds=MONITOR_MAX_AGE_SECONDS
    )


def current_monitor_sample_time(
    sample_time: datetime | None, received_at: datetime, previous_sample_time: datetime | None
) -> datetime | None:
    """Return the sample time, or None for missing, buffered, future, or stale samples.

    Firmware Timestamps carry whole seconds only, so a confirmation or full-sync
    record emitted in the same second as its predecessor is accepted in arrival
    order; only a strictly older device second is treated as buffered.
    """

    if (
        sample_time is None
        or sample_time.tzinfo is None
        or sample_time > received_at + timedelta(seconds=MONITOR_FUTURE_SKEW_SECONDS)
        or sample_time < received_at - timedelta(seconds=MONITOR_MAX_AGE_SECONDS)
        or (previous_sample_time is not None and sample_time < previous_sample_time)
    ):
        return None
    return sample_time


def monitor_sample_is_post_queue(sample_time: datetime, queued_at: datetime) -> bool:
    """Return whether device evidence is clearly newer than a server-clock boundary.

    The device clock may run up to ``MONITOR_FUTURE_SKEW_SECONDS`` ahead of the
    server, so device-second evidence must clear the boundary by that margin.
    This applies equally to queue, delivery and write-ahead journal boundaries.
    """

    return sample_time > queued_at + timedelta(seconds=MONITOR_FUTURE_SKEW_SECONDS)


def monitor_observed_at(sample_time: datetime, received_at: datetime) -> datetime:
    """Bound a device-clock sample by its server-clock receipt time.

    ``received_at`` is a hard server-clock upper bound for when the sample was
    taken, so a device clock running ahead is clamped to it and can never make
    a sample look newer than its own receipt. This is not a full clock-domain
    conversion: a device clock running *behind* the server is not corrected,
    so such a sample appears older than it really was. That error is one-sided
    and conservative for the ordering checks that use it (a sample that looks
    older than an upload receipt is treated as telemetry only and never rolls
    the newer uploaded baseline back), but it can also delay adopting a
    genuinely newer device-local change until the next later sample.
    """

    return min(sample_time, received_at)


def unsent_delivery_horizon(journaled_at: datetime) -> datetime:
    """Return the latest server time a write-ahead-journaled body could take effect.

    A body is only written after its journal is durable, inside a request the
    thermostat abandons after its own HTTP timeout. Evidence strictly newer than
    this horizon therefore postdates any delivery that may have happened.
    """

    return journaled_at + timedelta(seconds=DEVICE_HTTP_TIMEOUT_SECONDS)
