"""One task that owns an MCP connection from open to close.

The MCP SDK's clients are anyio context managers, and anyio only lets a cancel
scope be exited by the task that entered it. Opening a connection in one turn and
closing it in another breaks that rule: the exit raises, and a scope that was
already cancelled keeps rescheduling itself on the event loop for the life of the
process, burning CPU. A SessionHost enters and exits the contexts in its own task,
so callers can open and close from wherever they like.
"""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from typing import Any, TypeVar

from loguru import logger

T = TypeVar("T")

# How long a close waits for the connection to wind down before cancelling it.
_CLOSE_TIMEOUT_SECONDS = 5

# The event loop only keeps weak references to tasks.
_tasks: set[asyncio.Task] = set()


def _root_cause(exc: BaseException) -> BaseException:
    """The first real error inside the exception groups anyio wraps it in."""
    while isinstance(exc, BaseExceptionGroup):
        exc = exc.exceptions[0]
    return exc


class SessionHost:
    def __init__(self, name: str):
        self.name = name
        self._stop = asyncio.Event()
        self._ready: asyncio.Future[Any] | None = None
        self._task: asyncio.Task | None = None

    @property
    def closed(self) -> bool:
        """True once the connection is gone, including when the server dropped it."""
        return self._task is not None and self._task.done()

    async def open(self, connect: Callable[[AsyncExitStack], Awaitable[T]], timeout: float) -> T:
        """Run `connect` in the owning task and return its result.

        Raises TimeoutError after `timeout` seconds, or whatever `connect` failed
        with once its contexts have been unwound.
        """
        self._ready = asyncio.get_running_loop().create_future()
        self._task = asyncio.create_task(self._run(connect, self._ready), name=f"mcp-session-{self.name}")
        _tasks.add(self._task)
        self._task.add_done_callback(_tasks.discard)
        try:
            await asyncio.wait({self._ready}, timeout=timeout)
        except asyncio.CancelledError:
            self.abort()
            raise
        if not self._ready.done():
            self.abort()
            raise TimeoutError
        return self._ready.result()

    async def _run(self, connect: Callable[[AsyncExitStack], Awaitable[Any]], ready: asyncio.Future) -> None:
        try:
            async with AsyncExitStack() as stack:
                result = await connect(stack)
                if not ready.done():
                    ready.set_result(result)
                    await self._stop.wait()
        except (Exception, asyncio.CancelledError) as exc:
            # Nothing awaits this task, so its outcome is reported through `ready`.
            # A bare CancelledError here is the SDK's own, not the caller's.
            cause = _root_cause(exc)
            if ready.done():
                logger.debug("MCP session {} ended: {}", self.name, type(cause).__name__)
            elif isinstance(cause, asyncio.CancelledError):
                ready.set_exception(ConnectionError("failed connecting"))
            else:
                ready.set_exception(cause)

    def abort(self) -> None:
        """Drop the connection without waiting for it to wind down."""
        if self._ready is not None:
            self._ready.cancel()
        if self._task is not None:
            self._task.cancel()

    async def aclose(self) -> None:
        """Close the connection. Bounded, and never raises the connection's own errors."""
        if self._task is None:
            return
        if self._ready is not None and not self._ready.done():
            self.abort()
        self._stop.set()
        for _ in range(2):
            done, _pending = await asyncio.wait({self._task}, timeout=_CLOSE_TIMEOUT_SECONDS)
            if done:
                return
            self._task.cancel()
        logger.warning("MCP session {} did not close in time", self.name)
