"""Runs neighbouring read-only tool calls of one model response at the same time.

The agent loop still walks the calls in order: gates, results, checkpoints and
the transcript are the same as when each call waits for the one before it. Only
the waiting overlaps, because by the time the loop reaches a call its result is
already on the way.
"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from claw.core.tool_errors import Category, SideEffect, is_control_flow, tool_failure
from claw.core.turn_context import overlapping_calls
from claw.jobs.research import deferred_sources, record_source
from claw.providers.base import ToolCall
from claw.tools.registry import ToolRegistry


@dataclass
class _Started:
    name: str
    args: dict[str, Any]
    refusal: str | None
    task: asyncio.Task[str] | None
    # What web_fetch wants kept in the job's state. That state is one
    # revision-checked record, so only the loop itself may write it.
    sources: list[tuple[str, str, int]]


class ReadAhead:
    """The calls of one turn that were started before the loop reached them.

    Use as a context manager: leaving it by any route, including Stop, cancels
    whatever is still running.
    """

    def __init__(self, tools: ToolRegistry, limit: int) -> None:
        self._tools = tools
        self._limit = limit
        self._slots = asyncio.Semaphore(max(1, limit))
        self._running = 0
        self._started: dict[str, _Started] = {}

    async def __aenter__(self) -> "ReadAhead":
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        tasks = [s.task for s in self._started.values() if s.task is not None]
        self._started.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def __contains__(self, call_id: str) -> bool:
        return call_id in self._started

    def batch(
        self, calls: list[ToolCall], identity: Callable[[ToolCall], str], eligible: Callable[[ToolCall], bool]
    ) -> list[ToolCall]:
        """The leading calls that may overlap; empty when there is nothing to gain.

        Stops at the first call that is not a plain read, so a read never moves
        ahead of a write it was asked to follow.
        """
        if self._limit <= 1 or len(calls) < 2:
            return []
        batch: list[ToolCall] = []
        ids: set[str] = set()
        seen: set[str] = set()
        for call in calls:
            key = identity(call)
            tool = self._tools.get(call.name)
            if (
                not getattr(tool, "parallel_safe", False)
                or not call.id
                or call.id in ids
                or key in seen
                or not eligible(call)
            ):
                break
            batch.append(call)
            ids.add(call.id)
            seen.add(key)
        return batch if len(batch) > 1 else []

    def start(self, call: ToolCall, args: dict[str, Any], refusal: str | None, deadline: float | None) -> None:
        """Begin a call whose arguments passed the guardrail, or note its refusal."""
        sources: list[tuple[str, str, int]] = []
        task = None
        if refusal is None:
            task = asyncio.create_task(self._run(call.name, args, deadline, sources), name=f"read-ahead-{call.name}")
        self._started[call.id] = _Started(call.name, args, refusal, task, sources)

    async def _run(self, name: str, args: dict[str, Any], deadline: float | None, sources: list) -> str:
        deferred_sources.set(sources)
        async with self._slots:
            self._running += 1
            overlapping_calls.set(self._running)
            try:
                return await self._tools.execute(name, args, deadline=deadline)
            finally:
                self._running -= 1

    def guarded(self, call_id: str) -> tuple[dict[str, Any], str | None]:
        """The guardrail's verdict, so it is asked (and audited) once per call."""
        started = self._started[call_id]
        return started.args, started.refusal

    async def result(self, call_id: str) -> str:
        started = self._started[call_id]
        assert started.task is not None, "a refused call has no result"
        result = await started.task
        try:
            for source in started.sources:
                await record_source(*source)
        except Exception as exc:
            if is_control_flow(exc):
                raise
            # As when the page is fetched on its own: the model has to know,
            # because an answer citing an unsaved source fails its evidence check.
            return tool_failure(
                started.name,
                Category.EXECUTION_FAILED,
                "The page was fetched, but it could not be saved as a source. Fetch it again.",
                side_effect=SideEffect.NONE,
                retryable=True,
                exc=exc,
            )
        return result

    def done(self, call_id: str) -> None:
        started = self._started.pop(call_id, None)
        if started is not None and started.task is not None:
            started.task.cancel()  # no-op once finished
