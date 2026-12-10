"""The composed runtime for one thermostat."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from ..const import (
    ALERT_ID_EPOCH_OFFSET,
    LAST_SEEN_NOTIFY_INTERVAL_SECONDS,
    LIVENESS_TIMEOUT_SECONDS,
    MAX_ALERT_ID,
)
from .persistence import PersistenceTransactions
from .polling import RuntimePolling


@dataclass(slots=True)
class NuveRuntime(RuntimePolling):
    """Mutable runtime container for one thermostat.

    Behaviour is layered, each layer building only on the ones below it:
    state -> readiness -> transactions -> bootstrap -> command_lifecycle ->
    snapshots -> monitor -> polling -> this class (liveness, outdoor and
    forecast updates, shutdown).
    """

    def __post_init__(self) -> None:
        """Wire the persistence latch, then start the state-transition timeline."""

        self._persistence = PersistenceTransactions(
            tracer=self._tracer, on_fault=self._notify_listeners
        )
        self._tracer.note_control_block_reason(self.control_block_reason)

    def async_note_authenticated_contact(self, seen_at: datetime) -> None:
        """Record an authenticated request and reset the liveness timer.

        ``last_seen`` is always exact in memory. Listeners hear about it at once
        when the device becomes available, but a contact that only advances
        ``last_seen`` (a healthy 5 s poll) is published at most once per
        ``LAST_SEEN_NOTIFY_INTERVAL_SECONDS``; any other notification publishes
        it sooner. A backwards clock step is published immediately.

        ``monitor_is_fresh`` and ``outdoor_is_fresh`` expire with time and have
        no timer of their own; the poll is what re-evaluates them. A poll that
        finds either one changed since the last notification therefore bypasses
        the throttle, so staleness still reaches entities and Repairs within
        one poll interval.
        """

        was_available = self.state.available
        self.state = replace(self.state, available=True, last_seen=seen_at)
        published = self._published_last_seen
        if (
            not was_available
            or published is None
            or self._freshness() != self._published_freshness
            or not (
                timedelta(0)
                <= seen_at - published
                < timedelta(seconds=LAST_SEEN_NOTIFY_INTERVAL_SECONDS)
            )
        ):
            self._notify_listeners()
        self._liveness_timer.start(LIVENESS_TIMEOUT_SECONDS, self._async_mark_unavailable)

    def async_record_alert(self, alert_types: tuple[str, ...], *, received_at: datetime) -> int:
        """Record one acknowledged firmware alert push and return its alert ID.

        The ID is a positive signed 32-bit integer: seconds since a fixed 2023
        epoch, bumped past the previous ID so it is strictly increasing without
        a disk write (acknowledgement never waits on, or fails with, storage).
        Past ``MAX_ALERT_ID`` it saturates once, then wraps to 1 rather than
        repeating the previous ID.
        """

        previous = self.last_alert_id or 0
        alert_id = max(
            previous + 1,
            max(1, int(received_at.timestamp()) - ALERT_ID_EPOCH_OFFSET),
        )
        if alert_id > MAX_ALERT_ID:
            # Unreachable before 2091 with a sane clock; stay a valid Qt int
            # and never hand QML the same message ID twice in a row.
            alert_id = 1 if previous >= MAX_ALERT_ID else MAX_ALERT_ID
        self.last_alert_type = alert_types[0]
        self.last_alert_types = alert_types
        self.last_alert_at = received_at
        self.last_alert_id = alert_id
        self.alert_count += 1
        self._notify_listeners()
        return alert_id

    def async_record_startup_report(self, *, received_at: datetime) -> int:
        """Record one acknowledged startup recovery-image report; return the count."""

        self.last_startup_report_at = received_at
        self.startup_report_count += 1
        self._notify_listeners()
        return self.startup_report_count

    def _async_mark_unavailable(self) -> None:
        if not self.state.available:
            return
        self.authoritative_control_monitor_seen = False
        self.state = replace(self.state, available=False)
        self._notify_listeners()

    def async_set_outdoor_temperature(
        self,
        temperature_c: float | None,
        name: str,
        *,
        humidity_percent: float | None = None,
        weather: dict[str, str] | None = None,
        observed_at: datetime | None = None,
        source: str = "sensor",
    ) -> None:
        """Update the cached outdoor-temperature projection."""

        self._outdoor.update(
            temperature_c,
            name,
            humidity_percent=humidity_percent,
            weather=weather,
            observed_at=observed_at,
            source=source,
        )
        self._notify_listeners()

    def async_set_forecast(
        self,
        payload: dict[str, Any] | None,
        *,
        status: str,
        updated_at: datetime | None = None,
    ) -> None:
        """Cache one already validated forecast or select the firmware-safe no-op."""

        self._forecast.update(payload, status=status, updated_at=updated_at)
        self._notify_listeners()

    async def async_shutdown(self) -> None:
        """Cancel ephemeral callbacks without erasing durable safety journals."""

        async with self._persistence.lock:
            self._stopped = True
            if self._automatic_bootstrap_task is not None:
                self._automatic_bootstrap_task.cancel()
                self._automatic_bootstrap_task = None
            self._liveness_timer.cancel()
            self._bootstrap_timer.cancel()
            if self._pending_command is not None:
                self._complete_pending("stopped")
            self._listeners.clear()
