"""Neighbouring reads of one response overlap; everything else keeps its order."""

import asyncio
import threading
import time
from types import SimpleNamespace

import pytest
from mcp.types import ToolAnnotations

from claw.core.loop import AgentLoop
from claw.jobs.provider import ForegroundAccounting, foreground_accounting
from claw.jobs.research import record_source
from claw.providers.base import ChatResult, ToolCall
from claw.tools.base import Tool
from claw.tools.registry import ToolRegistry
from tests.conftest import FakeProvider


class _Tool(Tool):
    description = ""
    parameters = {"type": "object", "properties": {"q": {"type": "string"}}}

    def __init__(self, name, log, parallel_safe, delays=None):
        self.name, self.log, self.parallel_safe, self.delays = name, log, parallel_safe, delays or {}
        self.running = self.peak = 0

    async def execute(self, q: str = "", **_):
        self.log.append(f"start {q}")
        self.running += 1
        self.peak = max(self.peak, self.running)
        try:
            await asyncio.sleep(self.delays.get(q, 0.01))
        except asyncio.CancelledError:
            self.log.append(f"cancelled {q}")
            raise
        finally:
            self.running -= 1
        self.log.append(f"end {q}")
        return f"Error: {q}" if q.startswith("bad") else f"result {q}"


def _calls(*specs):
    return [ToolCall(id=f"c{i}", name=n, arguments={"q": q}) for i, (n, q) in enumerate(specs)]


def _loop(calls, *, limit=3, delays=None, **kwargs):
    log = []
    tools = ToolRegistry()
    read, write = _Tool("read", log, True, delays), _Tool("write", log, False, delays)
    tools.register(read)
    tools.register(write)
    provider = FakeProvider([[ChatResult(content=None, tool_calls=calls)], [ChatResult(content="done")]])
    return AgentLoop(provider, tools, max_parallel_reads=limit, **kwargs), read, log


async def _run(loop, events=None, **kwargs):
    return await loop.run_turn("t", [{"role": "user", "content": "x"}], (events if events is not None else []).append, **kwargs)


def _results(outcome):
    return [(m["tool_call_id"], m["content"]) for m in outcome.new_messages if m["role"] == "tool"]


async def test_reads_overlap_and_results_keep_the_order_the_model_asked_in():
    loop, read, _ = _loop(_calls(("read", "a"), ("read", "b"), ("read", "c")), delays={"a": 0.2, "b": 0.1, "c": 0.15})
    events = []
    started = time.monotonic()
    outcome = await _run(loop, events)
    assert time.monotonic() - started < 0.4
    assert read.peak == 3
    assert _results(outcome) == [("c0", "result a"), ("c1", "result b"), ("c2", "result c")]
    assert outcome.tool_calls == 3
    shown = [(e.type, e.call_id) for e in events if e.type in ("tool_started", "tool_finished")]
    assert sorted(shown) == sorted((t, f"c{i}") for i in range(3) for t in ("tool_started", "tool_finished"))


@pytest.mark.parametrize(("limit", "peak"), [(1, 1), (2, 2)])
async def test_the_limit_is_respected(limit, peak):
    loop, read, _ = _loop(_calls(*(("read", q) for q in "abcd")), limit=limit)
    outcome = await _run(loop)
    assert read.peak == peak
    assert [c for _, c in _results(outcome)] == [f"result {q}" for q in "abcd"]


async def test_a_read_never_crosses_a_write():
    loop, _, log = _loop(_calls(("read", "a"), ("read", "b"), ("write", "w"), ("read", "c"), ("read", "d")))
    await _run(loop)
    w0, w1 = log.index("start w"), log.index("end w")
    assert w1 == w0 + 1
    assert {e.split()[1] for e in log[:w0]} == {"a", "b"}
    assert {e.split()[1] for e in log[w1 + 1 :]} == {"c", "d"}


async def test_one_failed_read_does_not_affect_the_others():
    loop, _, _ = _loop(_calls(("read", "a"), ("read", "bad"), ("read", "c")))
    contents = [c for _, c in _results(await _run(loop))]
    assert contents[0] == "result a" and contents[1].startswith("Error") and contents[2] == "result c"


async def test_the_guardrail_sees_each_call_once_and_a_blocked_one_never_runs():
    asked = []

    def guard(_name, args):
        asked.append(args["q"])
        return ({"q": "masked"}, None) if args["q"] == "pii" else (args, "blocked" if args["q"] == "secret" else None)

    loop, _, log = _loop(_calls(("read", "a"), ("read", "secret"), ("read", "pii")), arg_guard=guard)
    contents = [c for _, c in _results(await _run(loop))]
    assert contents == ["result a", "Error: blocked", "result masked"]
    assert asked == ["a", "secret", "pii"]
    assert "start secret" not in log and "start pii" not in log


async def test_a_tool_the_caller_may_not_use_is_not_started():
    loop, _, log = _loop(_calls(("read", "a"), ("read", "b")))
    contents = [c for _, c in _results(await _run(loop, allowed_tools=frozenset({"write"})))]
    assert log == [] and all("not available" in c for c in contents)


async def test_reads_beside_a_connector_tool_that_is_not_loaded_yet():
    """The unloaded tool is answered without running; the reads still overlap."""
    loop, read, log = _loop(_calls(("read", "a"), ("read", "b"), ("mcp_demo", "x")), max_connector_tool_chars=1)
    connector = _Tool("mcp_demo", log, False)
    connector.connector = "demo"
    loop.tools.register(connector)
    contents = [c for _, c in _results(await _run(loop))]
    assert contents[:2] == ["result a", "result b"] and "was not run" in contents[2]
    assert read.peak == 2 and "start x" not in log


class _Session:
    def __init__(self):
        self.running = self.peak = 0
        self.asked = []
        self.timeouts = []

    async def call_tool(self, _name, kwargs, read_timeout_seconds):
        self.asked.append(kwargs["q"])
        self.timeouts.append(read_timeout_seconds.total_seconds())
        self.running += 1
        self.peak = max(self.peak, self.running)
        await asyncio.sleep(0.02)
        self.running -= 1
        return SimpleNamespace(content=[SimpleNamespace(text=f"found {kwargs['q']}")], isError=False)


async def _ask_connector(annotations, *before, **kwargs):
    from claw.core.connectors import McpToolProxy

    session = _Session()
    loop, _, _ = _loop(_calls(*before, *(("mcp_demo_search", q) for q in "abc")), **kwargs)
    loop.tools.register(
        McpToolProxy(session, "demo", "search", "", _Tool.parameters, annotations=annotations)
    )
    return session, [c for _, c in _results(await _run(loop))]


@pytest.mark.parametrize(
    ("annotations", "peak"),
    [
        (ToolAnnotations(readOnlyHint=True), 3),
        (ToolAnnotations(idempotentHint=True), 1),
        (ToolAnnotations(readOnlyHint=False), 1),
        (None, 1),
    ],
)
async def test_connector_tools_overlap_only_when_declared_read_only(annotations, peak):
    session, contents = await _ask_connector(annotations)
    assert session.peak == peak
    # A server that answers one at a time must not time out the calls it queues.
    assert session.timeouts == [60 * n for n in range(1, peak + 1)] + [60] * (3 - peak)
    assert contents == ["found a", "found b", "found c"]


def test_a_connection_shared_by_all_users_is_not_given_batches():
    from claw.core.connectors import McpToolProxy

    hint = ToolAnnotations(readOnlyHint=True)
    assert not McpToolProxy(None, "demo", "search", "", {}, annotations=hint, session_ref=lambda: None).parallel_safe


async def test_connector_calls_take_turns_in_a_durable_job():
    from claw.core.connectors import McpToolProxy
    from claw.jobs.provider import current_execution

    proxy = McpToolProxy(None, "demo", "search", "", {}, annotations=ToolAnnotations(readOnlyHint=True))
    assert proxy.parallel_safe
    token = current_execution.set(SimpleNamespace())
    try:
        assert not proxy.parallel_safe
    finally:
        current_execution.reset(token)


async def test_a_read_only_connector_tool_is_not_started_before_it_is_loaded():
    # Waiting for the read in front is what would give the others time to start.
    session, contents = await _ask_connector(
        ToolAnnotations(readOnlyHint=True), ("read", "r"), max_connector_tool_chars=1
    )
    assert session.asked == []
    assert contents[0] == "result r" and all("was not run" in c for c in contents[1:])


@pytest.mark.parametrize("package", ["claw", "sbot"])
async def test_the_search_connector_serves_calls_at_the_same_time(package, monkeypatch):
    import importlib

    from mcp.shared.memory import create_connected_server_and_client_session

    server = importlib.import_module(f"{package}.integrations.tavily_mcp_server")
    together = threading.Barrier(3, timeout=5)

    def search(_self, query, **_):
        together.wait()  # raises unless three calls are here at once
        return {"query": query}

    monkeypatch.setattr(server.TavilyClient, "search", search)
    async with create_connected_server_and_client_session(server.mcp._mcp_server) as session:
        hints = {t.name: t.annotations and t.annotations.readOnlyHint for t in (await session.list_tools()).tools}
        assert hints["search"] and hints["extract"]
        results = await asyncio.gather(*(session.call_tool("search", {"query": q}) for q in "abc"))
    assert [r.isError for r in results] == [False] * 3
    assert [q in r.content[0].text for q, r in zip("abc", results)] == [True] * 3


async def test_an_identical_read_waits_its_turn():
    loop, read, _ = _loop(_calls(("read", "a"), ("read", "a")))
    await _run(loop)
    assert read.peak == 1


async def test_stopping_the_turn_stops_every_read():
    loop, read, log = _loop(_calls(("read", "a"), ("read", "b")), delays={"a": 30, "b": 30})
    events = []
    turn = asyncio.create_task(_run(loop, events))
    while read.running < 2:
        await asyncio.sleep(0.001)
    turn.cancel()
    with pytest.raises(asyncio.CancelledError):
        await turn
    assert read.running == 0 and {"cancelled a", "cancelled b"} <= set(log)
    # Only the call the loop had reached was ever shown.
    assert [(e.type, e.call_id) for e in events] == [("tool_started", "c0"), ("tool_finished", "c0")]


async def test_a_turn_that_leaves_early_shows_no_failed_step_for_unreached_reads():
    class Handoff(Exception):
        pass

    async def leave(_data):
        raise Handoff

    loop, read, _ = _loop(_calls(("read", "a"), ("read", "b"), ("read", "c")), delays={"c": 30})
    events = []
    with pytest.raises(Handoff):
        await _run(loop, events, checkpoint=leave)
    assert read.running == 0
    assert [(e.type, e.call_id, getattr(e, "is_error", None)) for e in events] == [
        ("tool_started", "c0", None),
        ("tool_finished", "c0", False),
    ]


async def test_fetched_sources_are_saved_one_at_a_time_with_the_turns_own_checkpoints():
    """The job state is one revision-checked record: overlapping writes to it
    fail the turn, and a lost update drops a source."""

    class _Fetch(_Tool):
        async def execute(self, q: str = "", **_):
            text = await super().execute(q)
            await record_source(f"https://{q}", text, 200)
            return text

    saving, overlaps = 0, []

    class _State(ForegroundAccounting):
        async def persist(self):
            nonlocal saving
            # Noted, not raised: the registry would turn it into a tool error.
            overlaps.append(saving)
            saving += 1
            await asyncio.sleep(0.005)
            saving -= 1

    loop, _, log = _loop(_calls(("fetch", "a"), ("fetch", "b"), ("fetch", "c")))
    loop.tools.register(fetch := _Fetch("fetch", log, True))
    state = _State()
    token = foreground_accounting.set(state)

    async def save(data):
        await state.checkpoint({**state.state, "last": data.get("name", "checkpoint")})

    try:
        await _run(loop, before_tool=save, checkpoint=save)
    finally:
        foreground_accounting.reset(token)
    assert fetch.peak == 3
    assert set(overlaps) == {0}
    assert list(state.state["research_sources"]) == ["https://a", "https://b", "https://c"]


async def test_the_model_is_told_when_a_fetched_source_cannot_be_saved():
    class _Fetch(_Tool):
        async def execute(self, q: str = "", **_):
            await record_source(f"https://{q}", "text", 200)
            return f"page {q}"

    class _State(ForegroundAccounting):
        async def persist(self):
            raise OSError("database is away")

    loop, _, log = _loop(_calls(("fetch", "a"), ("fetch", "b")))
    loop.tools.register(_Fetch("fetch", log, True))
    token = foreground_accounting.set(_State())
    try:
        outcome = await _run(loop)
    finally:
        foreground_accounting.reset(token)
    contents = [c for _, c in _results(outcome)]
    assert all(c.startswith("Error") and "Fetch it again" in c for c in contents) and len(contents) == 2
    assert outcome.final_content == "done"


def test_only_plain_reads_are_marked_parallel_safe():
    import importlib
    import pkgutil

    import claw.tools
    from claw.core.loop import UNSAFE_TOOLS

    for module in pkgutil.iter_modules(claw.tools.__path__):
        importlib.import_module(f"claw.tools.{module.name}")

    def subclasses(cls):
        return {cls}.union(*(subclasses(c) for c in cls.__subclasses__()))

    marked = {
        c.name for c in subclasses(Tool) if c.__module__.startswith("claw.") and getattr(c, "parallel_safe", False) is True
    }
    assert marked == {"web_fetch", "read_file", "list_dir", "search_knowledge"}
    assert not marked & UNSAFE_TOOLS


def test_keyless_search_is_never_run_in_bursts():
    from claw.tools.web import WebSearchTool

    assert not WebSearchTool().parallel_safe
    assert WebSearchTool(brave_api_key="k").parallel_safe
