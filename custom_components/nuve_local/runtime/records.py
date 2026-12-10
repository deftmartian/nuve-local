"""Command journal records shared by the runtime layers."""

from __future__ import annotations

import asyncio
import copy
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from .rules import unsent_delivery_horizon

CommandKind = Literal["settings", "auto"]
ResponseSender = Callable[[dict[str, Any]], Awaitable[None]]


@dataclass(slots=True)
class PendingCommand:
    """One single-flight server-to-device synchronization change."""

    kind: CommandKind
    desired: dict[str, Any]
    payload: dict[str, Any]
    future: asyncio.Future[str]
    queued_at: datetime
    queued_baseline: dict[str, Any]
    revision: str | None = None
    delivered: bool = False
    delivered_at: datetime | None = None
    coherent_echo_received_at: datetime | None = None
    # Server receipt of a monitor record that matched ``desired`` from the
    # delivery second onward but arrived before any coherent echo. Combined with
    # a later coherent echo it confirms, so either arrival order works.
    matching_monitor_received_at: datetime | None = None


@dataclass(slots=True)
class UncertainCommand:
    """A delivered command whose result still needs authoritative evidence."""

    kind: CommandKind
    desired: dict[str, Any]
    # None is the durable write-ahead state: a response may be in flight, but
    # no server-clock boundary has yet been established after its body was sent.
    delivered_at: datetime | None
    revision: str | None = None
    # Server time at which the write-ahead journal was prepared. The body can
    # only have been written after it, so ``unsent_delivery_horizon`` gives a
    # sound causal boundary even when ``delivered_at`` was never recorded.
    journaled_at: datetime | None = None
    # The family revision before this command. Echoes rendered at or below it
    # cannot apply on firmware that requires strictly increasing revisions.
    prior_revision: str | None = None

    def evidence_boundary(self) -> datetime | None:
        """Return the server time after which evidence postdates any delivery."""

        if self.delivered_at is not None:
            return self.delivered_at
        if self.journaled_at is not None:
            return unsent_delivery_horizon(self.journaled_at)
        return None


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(UTC).isoformat() if value is not None else None


def serialize_uncertainty(uncertain: UncertainCommand) -> dict[str, Any]:
    """Return the durable journal form of an unresolved command."""

    return {
        "kind": uncertain.kind,
        "desired": copy.deepcopy(uncertain.desired),
        "delivered_at": _iso(uncertain.delivered_at),
        "revision": uncertain.revision,
        "journaled_at": _iso(uncertain.journaled_at),
        "prior_revision": uncertain.prior_revision,
    }
