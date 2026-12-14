"""Cached outdoor-condition and forecast projections served to the thermostat."""

from __future__ import annotations

import copy
import math
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from ..const import (
    FORECAST_STALE_GRACE_SECONDS,
    FORECAST_STATUS_PENDING,
    FORECAST_TRANSIENT_STATUSES,
    MAX_OUTDOOR_TEMPERATURE,
    MIN_OUTDOOR_TEMPERATURE,
    OUTDOOR_MAX_AGE_SECONDS,
)
from .rules import valid_humidity


def observation_is_fresh(observed_at: datetime | None, *, now: datetime | None = None) -> bool:
    """Return whether an outdoor observation is recent enough to serve.

    The single freshness rule shared by source selection and the served value: an
    observation is fresh for OUTDOOR_MAX_AGE_SECONDS, and a future timestamp is not.
    """

    if observed_at is None:
        return False
    age = ((now or datetime.now(UTC)) - observed_at).total_seconds()
    return 0 <= age <= OUTDOOR_MAX_AGE_SECONDS


@dataclass(slots=True)
class OutdoorConditions:
    """The latest validated outdoor observation, or an explicit unavailable state."""

    temperature_c: float | None = None
    observed_at: datetime | None = None
    humidity_percent: float | None = None
    weather: dict[str, str] | None = None
    location_name: str = "Local outdoor sensor"
    source: str = "unavailable"

    @property
    def is_fresh(self) -> bool:
        """Return whether the projected outdoor temperature is safe to serve."""

        return self.temperature_c is not None and observation_is_fresh(self.observed_at)

    def update(
        self,
        temperature_c: float | None,
        name: str,
        *,
        humidity_percent: float | None,
        weather: dict[str, str] | None,
        observed_at: datetime | None,
        source: str,
    ) -> None:
        """Validate and store one observation; an invalid temperature clears it."""

        if (
            temperature_c is None
            or not math.isfinite(temperature_c)
            or not MIN_OUTDOOR_TEMPERATURE <= temperature_c <= MAX_OUTDOOR_TEMPERATURE
        ):
            self.temperature_c = None
            self.observed_at = None
            self.humidity_percent = None
            self.weather = None
            self.location_name = name
            self.source = "unavailable"
            return
        if humidity_percent is not None and not valid_humidity(humidity_percent):
            humidity_percent = None
        if (
            not isinstance(weather, dict)
            or set(weather) != {"icon", "description"}
            or not all(isinstance(value, str) and value for value in weather.values())
        ):
            weather = None
        self.temperature_c = temperature_c
        self.observed_at = observed_at or datetime.now(UTC)
        self.humidity_percent = humidity_percent
        self.weather = copy.deepcopy(weather)
        self.location_name = name
        self.source = source


@dataclass(slots=True)
class ForecastCache:
    """The last already-validated forecast and its fetch status."""

    payload: dict[str, Any] | None = None
    updated_at: datetime | None = None
    status: str = "not_configured"
    # Non-wire metadata: which forecast type produced the payload and, per date,
    # which period supplied each bound. Never served to the thermostat.
    source_type: str | None = None
    provenance: list[dict[str, Any]] = field(default_factory=list)
    # When the cached payload was fetched; it outlives transient failures.
    fetched_at: datetime | None = None

    @property
    def healthy(self) -> bool:
        """Return whether the latest refresh produced a validated forecast."""

        return self.payload is not None and self.status == "ok"

    @property
    def pending(self) -> bool:
        """Return whether a configured source has not finished its first refresh."""

        return self.status == FORECAST_STATUS_PENDING

    def servable(self, *, now: datetime | None = None) -> bool:
        """Return whether the cached forecast may still be shown on the device.

        A fresh forecast is servable; so is the last good one while refreshes
        fail transiently, until it is FORECAST_STALE_GRACE_SECONDS old.
        """

        if self.payload is None or self.fetched_at is None:
            return False
        if self.status != "ok" and self.status not in FORECAST_TRANSIENT_STATUSES:
            return False
        age = ((now or datetime.now(UTC)) - self.fetched_at).total_seconds()
        return age <= FORECAST_STALE_GRACE_SECONDS

    def update(
        self,
        payload: dict[str, Any] | None,
        *,
        status: str,
        updated_at: datetime | None,
        source_type: str | None = None,
        provenance: list[dict[str, Any]] | None = None,
    ) -> None:
        """Store one forecast result, or record a refresh that produced none.

        A transient failure keeps the last good forecast (servable until its
        grace expires); any other outcome without a payload clears it.
        """

        self.status = status
        self.updated_at = updated_at or datetime.now(UTC)
        if payload is not None:
            self.payload = copy.deepcopy(payload)
            self.fetched_at = self.updated_at
            self.source_type = source_type
            self.provenance = copy.deepcopy(provenance) if provenance else []
            return
        if status in FORECAST_TRANSIENT_STATUSES and self.servable(now=self.updated_at):
            return
        self.payload = None
        self.fetched_at = None
        self.source_type = None
        self.provenance = []

    @property
    def row_count(self) -> int:
        """Return how many dated rows the cached forecast carries."""

        rows = self.payload.get("list") if self.payload is not None else None
        return len(rows) if isinstance(rows, list) else 0
