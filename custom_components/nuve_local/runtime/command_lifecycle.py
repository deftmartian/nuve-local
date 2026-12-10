"""The single-flight HA command lifecycle: queue, wait, confirm and uncertainty."""

from __future__ import annotations

import asyncio
import contextlib
import copy
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, Literal

from ..commands import expand_settings_changes, validated_auto_changes, validated_settings_changes
from ..errors import (
    CommandOutcomeUncertainError,
    CommandTimeoutError,
    ControlBusyError,
    ControlDisabledError,
    ControlNotReadyError,
    ControlStateChangedError,
    RuntimeStoppedError,
    require,
)
from ..models import NuveState
from ..protocol import next_revision
from ..trace import elapsed_ms
from .bootstrap import RuntimeBootstrap
from .records import PendingCommand
from .rules import (
    changed_fields,
    command_payload,
    latest_revision,
    monitor_sample_is_post_queue,
    values_match,
)


class RuntimeCommands(RuntimeBootstrap):
    """Queue one HA write, wait for evidence, and resolve or retain its outcome."""

    __slots__ = ()

    async def async_request_settings_change(self, changes: dict[str, Any]) -> None:
        """Queue settings changes and wait for matching monitor telemetry."""

        async with self._persistence.lock:
            self._assert_ready("settings")
            baseline = require(self.settings_snapshot, "settings baseline")
            desired = validated_settings_changes(changes)
            desired = expand_settings_changes(baseline, desired)
            desired = changed_fields(desired, baseline)
            if not desired:
                return
            payload = command_payload(baseline, desired)
            pending = self._queue_command_locked("settings", desired, payload)
        await self._wait_for_command(pending)

    async def async_request_auto_mode_change(self, changes: dict[str, Any]) -> None:
        """Queue auto-range changes and wait for matching device state."""

        async with self._persistence.lock:
            self._assert_ready("auto")
            baseline = require(self.auto_mode_snapshot, "Auto baseline")
            desired = validated_auto_changes(changes)
            desired = changed_fields(desired, baseline)
            if not desired:
                return
            payload = command_payload(baseline, desired)
            if float(payload["auto_temp_low"]) >= float(payload["auto_temp_high"]):
                raise ControlNotReadyError
            pending = self._queue_command_locked("auto", desired, payload)
        await self._wait_for_command(pending)

    async def async_assert_control_ready(self, kind: Literal["settings", "auto"]) -> None:
        """Raise the same control error a write would, for an HA no-op request.

        Re-submitting the value Home Assistant already shows sends nothing, but
        must not report success while a command is in flight, an outcome is
        uncertain, control is disabled or a schedule owns the setpoint.
        """

        self._assert_ready(kind)

    def _queue_command_locked(
        self,
        kind: Literal["settings", "auto"],
        desired: dict[str, Any],
        payload: dict[str, Any],
    ) -> PendingCommand:
        if self._pending_command is not None:
            raise ControlBusyError
        future = asyncio.get_running_loop().create_future()
        baseline = require(
            self.settings_snapshot if kind == "settings" else self.auto_mode_snapshot,
            f"{kind} baseline",
        )
        pending = PendingCommand(
            kind=kind,
            desired=copy.deepcopy(desired),
            payload=copy.deepcopy(payload),
            future=future,
            queued_at=datetime.now(UTC),
            queued_baseline={key: copy.deepcopy(baseline[key]) for key in desired},
        )
        self._pending_command = pending
        self._tracer.record("command", family=kind, result="queued", at=pending.queued_at)
        self._notify_listeners()
        return pending

    async def _wait_for_command(self, pending: PendingCommand) -> None:
        """Wait outside the coordinator lock, then clean up under it."""

        future = pending.future
        try:
            result = await asyncio.wait_for(
                asyncio.shield(future), timeout=self.command_timeout_seconds
            )
        except TimeoutError:
            # The caller can be cancelled while the release waits for the lock
            # (for example a poll holding it across a journal write). Shield the
            # release so that cancellation cannot leak the single-flight slot.
            result = await asyncio.shield(self._shielded_release(pending))
        except asyncio.CancelledError:
            # A second cancellation while waiting for the lock must not leak the
            # single-flight slot; the shielded release always runs to completion.
            release = self._shielded_release(pending)
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.shield(release)
            raise

        if result == "confirmed":
            return
        if result == "timeout":
            raise CommandTimeoutError
        if result == "state_changed":
            raise ControlStateChangedError
        if result == "stopped":
            raise RuntimeStoppedError
        if result == "not_ready":
            raise ControlNotReadyError
        raise CommandOutcomeUncertainError

    def _shielded_release(self, pending: PendingCommand) -> asyncio.Future[str]:
        """Start a release task that outlives the waiter's own cancellation."""

        return asyncio.ensure_future(self._async_release_pending(pending))

    async def _async_release_pending(self, pending: PendingCommand) -> str:
        """Withdraw a command whose waiter stopped, serialized with poll delivery."""

        future = pending.future
        async with self._persistence.lock:
            if future.done() and not future.cancelled():
                return future.result()
            if self._pending_command is pending:
                self._pending_command = None
                self._notify_listeners()
            return "outcome_uncertain" if pending.delivered else "timeout"

    def _assert_ready(self, kind: Literal["settings", "auto"]) -> None:
        if not self.control_enabled:
            raise ControlDisabledError
        if self.uncertain_command is not None:
            raise CommandOutcomeUncertainError
        if self._pending_command is not None:
            raise ControlBusyError
        if not self.can_enable_control:
            raise ControlNotReadyError
        if self.schedule_authority_block_reason is not None:
            raise ControlNotReadyError
        if kind == "auto" and not self.has_auto_mode_baseline:
            raise ControlNotReadyError

    def _complete_pending(self, result: str) -> None:
        pending = self._pending_command
        if pending is None:
            return
        self._pending_command = None
        self._tracer.record(
            "command",
            family=pending.kind,
            result=result,
            duration_ms=elapsed_ms(pending.queued_at, datetime.now(UTC)),
        )
        self._notify_listeners()
        if not pending.future.done():
            pending.future.set_result(result)

    def _settings_owned_upload_result(
        self, incoming: dict[str, Any], received_at: datetime
    ) -> str | None:
        """Resolve Settings-owned fields from the post-GET complete upload."""

        desired: dict[str, Any] | None = None
        delivered_at: datetime | None = None
        pending = self._pending_command
        if (
            pending is not None
            and pending.kind == "settings"
            and pending.delivered
            and self._settings_upload_owns(pending.desired)
        ):
            desired = pending.desired
            delivered_at = pending.delivered_at
        elif (
            self.uncertain_command is not None
            and self.uncertain_command.kind == "settings"
            and self._settings_upload_owns(self.uncertain_command.desired)
        ):
            desired = self.uncertain_command.desired
            # Upload receipt and the journal boundary share the server clock.
            # Without a recorded delivery time, only uploads after the latest
            # moment the journaled body could have reached the device count.
            delivered_at = self.uncertain_command.evidence_boundary()
        if delivered_at is None or desired is None or received_at <= delivered_at:
            return None
        return "confirmed" if values_match(desired, incoming) else "state_changed"

    @staticmethod
    def _settings_upload_owns(desired: dict[str, Any]) -> bool:
        keys = set(desired)
        return keys in ({"fan"}, {"backlight"}, {"settings"})

    def _delivered_echo_changes(
        self,
        kind: Literal["settings", "auto"],
        incoming: dict[str, Any],
        *,
        received_at: datetime,
    ) -> frozenset[str]:
        """Return exact queued fields in a coherent post-delivery echo."""

        pending = self._pending_command
        if (
            pending is None
            or pending.kind != kind
            or not pending.delivered
            or pending.delivered_at is None
            or received_at <= pending.delivered_at
            or not values_match(pending.desired, incoming)
        ):
            return frozenset()
        return frozenset(pending.desired)

    @staticmethod
    def _monitor_command_fields(
        kind: Literal["settings", "auto"], state: NuveState
    ) -> dict[str, Any]:
        """Project the command-owned fields one monitor record carries."""

        actual: dict[str, Any] = {}
        if kind == "settings":
            if state.target_temperature is not None:
                actual["temp"] = state.target_temperature
            if state.mode is not None:
                actual["mode_id"] = int(state.mode)
        else:
            if state.auto_temperature_low is not None:
                actual["auto_temp_low"] = state.auto_temperature_low
            if state.auto_temperature_high is not None:
                actual["auto_temp_high"] = state.auto_temperature_high
        return actual

    def _confirm_from_monitor(self, state: NuveState) -> bool:
        pending = self._pending_command
        if (
            pending is None
            or not pending.delivered
            or pending.delivered_at is None
            or state.sample_time is None
        ):
            return False
        actual = self._monitor_command_fields(pending.kind, state)
        if not values_match(pending.desired, actual):
            if any(
                key in actual and not values_match({key: value}, actual)
                for key, value in pending.desired.items()
            ):
                # Newer telemetry contradicts an earlier same-second match.
                pending.matching_monitor_received_at = None
            return False
        evidence = self._monitor_evidence_order(
            state,
            pending,
            delivered_at=pending.delivered_at,
            sample_time=state.sample_time,
        )
        if evidence == "unordered":
            # Firmware emits protobuf Timestamp seconds without a useful
            # subsecond component, so this may be the delivery-second record
            # that precedes the coherent echo over HTTP. Keep it; the echo
            # confirms the command when it arrives.
            pending.matching_monitor_received_at = state.last_seen
            return False
        if evidence != "post_delivery":
            return False
        self._commit_monitor_confirmation(pending, state.sample_time)
        return True

    def _commit_monitor_confirmation(self, pending: PendingCommand, sample_time: datetime) -> None:
        """Adopt a monitor-confirmed command into the baselines and resolve it."""

        if pending.kind == "settings":
            confirmed_revision = next_revision(
                latest_revision(
                    self.settings_revision_floor,
                    latest_revision(self.settings_revision, pending.revision),
                ),
                now=sample_time,
            )
            confirmed_settings = copy.deepcopy(require(self.settings_snapshot, "settings baseline"))
            confirmed_settings.update(copy.deepcopy(pending.desired))
            self.settings_snapshot = confirmed_settings
            self.settings_revision = confirmed_revision
            self.settings_revision_floor = confirmed_revision
            self.live_data_command_time = pending.revision
            self.state = replace(self.state, settings_revision=confirmed_revision)
        else:
            confirmed_revision = next_revision(
                latest_revision(
                    self.auto_revision_floor,
                    latest_revision(self.auto_mode_revision, pending.revision),
                ),
                now=sample_time,
            )
            confirmed_auto = copy.deepcopy(require(self.auto_mode_snapshot, "Auto baseline"))
            confirmed_auto.update(copy.deepcopy(pending.desired))
            self.auto_mode_snapshot = confirmed_auto
            self.auto_mode_revision = confirmed_revision
            self.auto_revision_floor = confirmed_revision
        self.uncertain_command = None
        self._complete_pending("confirmed")

    @staticmethod
    def _monitor_evidence_order(
        state: NuveState,
        pending: PendingCommand,
        *,
        delivered_at: datetime,
        sample_time: datetime,
    ) -> Literal["post_delivery", "unordered", "pre_delivery"]:
        """Order matching monitor evidence across device-second and server clocks.

        ``post_delivery``: the record provably follows delivery. ``unordered``:
        it comes from the delivery second onward and reached the server after
        delivery, but nothing yet attributes it to the applied body; a coherent
        post-delivery echo supplies that proof, in either arrival order.
        ``pre_delivery``: it cannot be attributed to this command.
        """

        # Same future-skew margin as the queue boundary: a device clock running
        # ahead must not make a pre-delivery sample look post-delivery.
        if monitor_sample_is_post_queue(sample_time, delivered_at):
            return "post_delivery"

        # Firmware emits protobuf Timestamp seconds without a useful subsecond
        # component, so a matching record from the delivery second can sort
        # before the server's microsecond boundary.
        delivery_second = delivered_at.replace(microsecond=0)
        if (
            state.last_seen is None
            or state.last_seen <= delivered_at
            or sample_time < delivery_second
        ):
            return "pre_delivery"
        echo_received_at = pending.coherent_echo_received_at
        if echo_received_at is not None and echo_received_at > delivered_at:
            # Echo first, then monitor: the coherent post-delivery full upload
            # proves the body was received with exactly the desired values.
            return "post_delivery"
        return "unordered"

    def _echo_confirms_matching_monitor(
        self,
        kind: Literal["settings", "auto"],
        *,
        canonical_echo: bool,
        permitted_changes: frozenset[str],
    ) -> bool:
        """Return whether a coherent echo completes a remembered monitor match.

        This is the monitor-then-echo order of ``_monitor_evidence_order``: a
        matching delivery-second monitor record arrived first and the coherent
        post-delivery echo (``permitted_changes`` already proves it postdates
        delivery and carries exactly the desired values) arrives second.
        """

        pending = self._pending_command
        return bool(
            pending is not None
            and pending.kind == kind
            and canonical_echo
            and permitted_changes
            and pending.matching_monitor_received_at is not None
        )

    def _resolve_uncertainty_from_monitor(self, state: NuveState) -> bool:
        """Clear uncertainty only from a complete field-owning monitor snapshot."""

        uncertain = self.uncertain_command
        pending = self._pending_command
        boundary = uncertain.evidence_boundary() if uncertain is not None else None
        if (
            uncertain is None
            or boundary is None
            or (pending is not None and pending.delivered and pending.kind == uncertain.kind)
            or not state.monitor_is_sync
            or state.sample_time is None
            or not monitor_sample_is_post_queue(state.sample_time, boundary)
        ):
            return False
        # A full monitor owns the active temperature/mode and Auto bounds, but
        # not the configured fan mode or circulation minutes. Those
        # fan fields can be resolved only by a later complete Settings upload.
        # Keep unknown future Settings fields fail-closed for the same reason.
        if uncertain.kind == "settings":
            if not set(uncertain.desired).issubset({"temp", "mode_id"}):
                return False
            complete_family = state.target_temperature is not None and state.mode is not None
        else:
            complete_family = (
                state.auto_temperature_low is not None and state.auto_temperature_high is not None
            )
        if complete_family:
            self.uncertain_command = None
            self._notify_listeners()
            return True
        return False

    def _trace_monitor_result(
        self,
        pending: PendingCommand | None,
        pending_kind: Literal["settings", "auto"] | None,
    ) -> None:
        """Record whether one monitor transaction resolved the active command."""

        if pending is None:
            return
        result = (
            pending.future.result()
            if pending.future.done() and not pending.future.cancelled()
            else "not_confirmed"
        )
        self._tracer.record("monitor_confirmation", family=pending_kind, result=result)
        if result != "not_confirmed":
            self._tracer.record(
                "command",
                family=pending_kind,
                result=result,
                duration_ms=elapsed_ms(pending.queued_at, datetime.now(UTC)),
            )
