"""One broken connector must not cost the others their sessions, the user a
wait, or the process a CPU core. Both connector managers are held to it."""

import asyncio
import importlib
import time
from datetime import datetime, timezone
from types import SimpleNamespace as NS

import anyio
import pytest

from claw.api.connector_shared import connector_global_summary
from claw.core.mcp_session import SessionHost


@pytest.fixture(params=["claw", "sbot"])
def impl(request):
    module = importlib.import_module(f"{request.param}.core.connectors")
    return module, importlib.import_module(f"{request.param}.tools.registry").ToolRegistry


def _row(name, owner="u", url="https://example.invalid"):
    return NS(name=name, owner_id=owner, id=name, updated_at=datetime.now(timezone.utc),
              kind="mcp", timeout_ms=None, transport="http", env={}, url=url)


class _Store:
    def __init__(self, own=(), pool=()):
        self.own, self.pool = list(own), list(pool)

    async def enabled_for_user(self, _user):
        return self.own

    async def enabled_for_global(self):
        return self.pool


class _Session:
    def __init__(self):
        self.lost = False

    async def list_tools(self, cursor=None):
        if self.lost:
            raise anyio.ClosedResourceError
        return NS(tools=[NS(name="run", description="", inputSchema={})], nextCursor=None)


class _Servers:
    """Fake servers: `down` ones refuse, `slow` ones take a while to answer."""

    def __init__(self):
        self.down, self.slow = set(), {}
        self.connects, self.closed = [], []
        self.sessions = {}

    async def connect(self, stack, row):
        self.connects.append(row.name)
        await asyncio.sleep(self.slow.get(row.name, 0))
        if row.name in self.down:
            raise RuntimeError("refused")
        stack.callback(self.closed.append, row.name)
        session = self.sessions[row.name] = _Session()
        return session, await session.list_tools()


def _manager(impl, monkeypatch, own=(), pool=(), cooldown=0):
    manager = impl[0].ConnectorManager(_Store(own, pool), error_retry_cooldown_seconds=cooldown)
    servers = _Servers()
    monkeypatch.setattr(manager, "_connect_and_list", servers.connect)
    return manager, servers, impl[1]()


async def _until(check):
    async with asyncio.timeout(2):
        while not check():
            await asyncio.sleep(0.001)


async def test_a_retry_leaves_healthy_sessions_alone_and_nobody_waits(impl, monkeypatch):
    manager, servers, registry = _manager(impl, monkeypatch, own=[_row("bad"), _row("good")])
    servers.down.add("bad")
    await manager.sync_tools("u", registry)
    good = servers.sessions["good"]

    servers.slow["bad"] = 0.3
    started = time.monotonic()
    await manager.sync_tools("u", registry)

    assert time.monotonic() - started < 0.15
    assert servers.connects.count("good") == 1
    assert servers.closed == []
    assert registry.get("mcp_good_run")._session is good
    await manager.shutdown()


async def test_a_recovered_connector_appears_without_another_sync(impl, monkeypatch):
    manager, servers, registry = _manager(impl, monkeypatch, own=[_row("bad"), _row("good")])
    servers.down.add("bad")
    await manager.sync_tools("u", registry)
    servers.down.clear()
    await manager.sync_tools("u", registry)

    await _until(lambda: registry.has("mcp_bad_run"))
    assert (await manager.status("u"))["bad"]["tool_names"] == ["mcp_bad_run"]
    # Sorted, whoever connected last: the order is part of the cached prompt.
    assert manager._users["u"].tool_names == ["mcp_bad_run", "mcp_good_run"]
    await manager.shutdown()


async def test_a_shared_connector_is_retried_in_the_background_too(impl, monkeypatch):
    manager, servers, registry = _manager(impl, monkeypatch, pool=[_row("shared", None)])
    servers.down.add("shared")
    await manager.sync_tools("u", registry)
    servers.down.clear()
    servers.slow["shared"] = 0.1
    started = time.monotonic()
    await manager.sync_tools("u", registry)
    assert time.monotonic() - started < 0.08

    await _until(lambda: registry.has("mcp_shared_run"))
    await manager.shutdown()


async def test_editing_one_connector_reconnects_only_that_one(impl, monkeypatch):
    manager, servers, registry = _manager(impl, monkeypatch, own=[_row("a"), _row("b")])
    await manager.sync_tools("u", registry)
    manager.store.own[0] = _row("a")

    await manager.sync_tools("u", registry)

    assert servers.closed == ["a"]
    assert servers.connects.count("a") == 2 and servers.connects.count("b") == 1
    await manager.shutdown()


async def test_removing_a_connector_cancels_its_retry(impl, monkeypatch):
    manager, servers, registry = _manager(impl, monkeypatch, own=[_row("gone")])
    servers.down.add("gone")
    await manager.sync_tools("u", registry)
    servers.down.clear()
    servers.slow["gone"] = 0.05
    await manager.sync_tools("u", registry)
    manager.store.own.clear()
    await manager.sync_tools("u", registry)

    await asyncio.sleep(0.1)
    assert not registry.has("mcp_gone_run")
    assert manager._users["u"].tracked_names() == set()


async def test_a_dropped_connection_is_reopened_by_the_next_sync(impl, monkeypatch):
    manager, servers, registry = _manager(impl, monkeypatch, own=[_row("a")])
    await manager.sync_tools("u", registry)
    lost = servers.sessions["a"]
    lost.lost = True
    state = manager._users["u"]
    state.workers["a"].wake.set()  # what a tool call on the dead session does
    await _until(lambda: state.stacks["a"].closed)

    await manager.sync_tools("u", registry)
    await _until(lambda: servers.connects == ["a", "a"] and not state.retries)
    assert registry.get("mcp_a_run")._session is not lost
    await manager.shutdown()


async def test_a_cancelled_first_sync_does_not_hide_the_connector(impl, monkeypatch):
    manager, servers, registry = _manager(impl, monkeypatch, own=[_row("fast"), _row("slow")])
    servers.slow["slow"] = 30
    sync = asyncio.create_task(manager.sync_tools("u", registry))
    await _until(lambda: "fast" in servers.sessions)
    sync.cancel()
    with pytest.raises(asyncio.CancelledError):
        await sync
    await _until(lambda: servers.closed == ["fast"])

    servers.slow.clear()
    await manager.sync_tools("u", registry)
    assert registry.has("mcp_fast_run") and registry.has("mcp_slow_run")
    await manager.shutdown()


@pytest.mark.parametrize("phase", ["first connect", "background retry"])
async def test_an_invalidate_during_a_connect_is_not_lost(impl, monkeypatch, phase):
    """An OAuth grant that lands while the connector is still failing for want of it."""
    manager, servers, registry = _manager(impl, monkeypatch, own=[_row("a")], cooldown=60)
    servers.down.add("a")
    if phase == "background retry":
        await manager.sync_tools("u", registry)
        manager._users["u"].errored_monotonic["a"] -= 120
    servers.slow["a"] = 0.05
    before = len(servers.connects)
    sync = asyncio.create_task(manager.sync_tools("u", registry))
    await _until(lambda: len(servers.connects) > before)
    await manager.invalidate("u")
    await sync
    await _until(lambda: not manager._users["u"].retries)

    servers.down.clear()
    await manager.sync_tools("u", registry)  # inside the cooldown
    assert registry.has("mcp_a_run")
    await manager.shutdown()


async def test_dropping_a_grant_closes_the_session_even_after_an_invalidate(monkeypatch):
    impl = importlib.import_module("claw.core.connectors"), importlib.import_module("claw.tools.registry").ToolRegistry
    manager, servers, registry = _manager(impl, monkeypatch, own=[_row("a"), _row("b")])
    await manager.sync_tools("u", registry)
    await manager.invalidate("u")

    await manager.close_deauthorized("u", "a")

    assert servers.closed == ["a"]
    assert not registry.has("mcp_a_run") and registry.has("mcp_b_run")
    await manager.shutdown()


@pytest.mark.parametrize("via", ["edit", "disconnect"])
async def test_a_cancelled_close_still_closes_the_session(impl, monkeypatch, via):
    manager, servers, registry = _manager(impl, monkeypatch, own=[_row("a")])
    await manager.sync_tools("u", registry)
    worker = manager._users["u"].workers["a"]
    stopping = asyncio.Event()

    async def never_stops():
        stopping.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(worker, "stop", never_stops)
    manager.store.own[0] = _row("a")
    closing = asyncio.create_task(
        manager.sync_tools("u", registry) if via == "edit" else manager.disconnect_user("u")
    )
    await stopping.wait()
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing

    await _until(lambda: servers.closed == ["a"])
    await manager.shutdown()


async def _loop_callbacks_while_idle(monkeypatch) -> int:
    loop, calls = asyncio.get_running_loop(), 0
    real = loop.call_soon

    def counting(*args, **kwargs):
        nonlocal calls
        calls += 1
        return real(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(loop, "call_soon", counting)
        await asyncio.sleep(0.1)
    return calls


async def test_a_refused_http_connector_leaves_nothing_spinning(impl, monkeypatch):
    """Against the real SDK. A cancel scope exited by another task than the one
    that entered it reschedules itself on every loop iteration, forever."""
    server = await asyncio.start_server(lambda _r, w: w.close(), "127.0.0.1", 0)
    url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/mcp"
    server.close()
    manager = impl[0].ConnectorManager(_Store(pool=[_row("dead", None, url)]), error_retry_cooldown_seconds=0)

    await manager.sync_global()
    assert (await manager.status_global())["dead"]["status"] == "error"
    assert await _loop_callbacks_while_idle(monkeypatch) < 100
    await manager.shutdown()
    assert await _loop_callbacks_while_idle(monkeypatch) < 100


async def test_a_session_may_be_opened_and_closed_by_different_tasks():
    entered_by, exited_by = [], []

    async def connect(stack):
        entered_by.append(asyncio.current_task())
        await stack.enter_async_context(anyio.create_task_group())
        stack.callback(lambda: exited_by.append(asyncio.current_task()))
        return "session"

    host = SessionHost("x")
    assert await asyncio.create_task(host.open(connect, 1)) == "session"
    assert not host.closed
    await asyncio.create_task(host.aclose())
    assert host.closed
    assert entered_by == exited_by


def test_users_do_not_see_where_a_shared_connector_failed_to_connect():
    status = {"status": "error", "error": "Server error '500' for url 'http://10.0.0.5:9000/mcp'"}
    row = NS(id="1", name="hr", description="", kind="mcp", transport="http", enabled=True)
    summary = connector_global_summary(row, status)
    assert summary["runtime"]["status"] == "error"
    assert "10.0.0.5" not in str(summary)
    # The admin's own view reads the same dict and must keep the cause.
    assert "10.0.0.5" in status["error"]
