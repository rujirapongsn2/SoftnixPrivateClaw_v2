"""Ambient per-turn context for tools that need to know which session they're
running in, without threading `session_id` through every tool's signature.

Set once at the top of a turn (see AgentRuntime._process_turn) and read by
session-scoped tools like `update_plan`. A ContextVar — not an attribute on the
per-user agent — because one user can have several sessions running turns
concurrently (web + Telegram, two tabs, a scheduled run): they share the cached
per-user agent and its tool instances, so a plain attribute would race between
turns, whereas a ContextVar is isolated per async task and propagates across
`await` within that task.
"""

import contextvars
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, fields
from typing import Any

current_session_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "claw_current_session_id", default=None
)

# `time.monotonic()` value past which the turn that is running has no time left.
# The agent loop only checks its own budget *between* iterations, so a tool that
# starts a nested agent (spawn, workflow) would otherwise be free to run its own
# full budget on top of the parent's. Tools that can outlive a turn read this and
# clamp themselves to what is left. None = no deadline in effect.
current_turn_deadline: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "claw_current_turn_deadline", default=None
)


@dataclass
class TurnTimings:
    """Where one turn's wall time went, in milliseconds.

    One instance spans the whole turn, and a resumed job starts from the totals
    saved in its metrics, so all segments add up as they do for `duration_ms`.
    `connector_sync_ms` is part of `setup_ms`; `confirm_ms` is time spent waiting
    for the user to approve a tool, kept apart so it never reads as a slow tool.
    """

    setup_ms: int = 0
    connector_sync_ms: int = 0
    model_ms: int = 0
    tool_ms: int = 0
    confirm_ms: int = 0

    @classmethod
    def from_metrics(cls, saved: dict[str, Any] | None) -> "TurnTimings":
        return cls(**{f.name: int((saved or {}).get(f.name) or 0) for f in fields(cls)})

    def add(self, name: str, started: float) -> None:
        """Add the time since `started` (a `time.monotonic()` value) to a field."""
        setattr(self, name, getattr(self, name) + max(0, int((time.monotonic() - started) * 1000)))

    @contextmanager
    def measure(self, name: str) -> Iterator[None]:
        started = time.monotonic()
        try:
            yield
        finally:
            self.add(name, started)

    def as_metrics(self) -> dict[str, int]:
        return asdict(self)

# How many of the turn's calls were running when this one started, itself
# included. A server that answers one call at a time keeps it waiting that long.
overlapping_calls: contextvars.ContextVar[int] = contextvars.ContextVar("overlapping_calls", default=1)
