"""Large connectors are sent to the model by tool name until it needs them.

Run through both real agent loops with a scripted model, so what is checked is
what the model is sent and which tools actually run.
"""

import json

import pytest

import claw.core.loop
import claw.tools.base
import claw.tools.registry
import sbot.core.loop
import sbot.tools.base
import sbot.tools.registry
from claw.config import LLMSettings as ClawLLMSettings
from claw.core.tool_offer import LOAD_TOOL
from claw.providers.base import ChatResult, ToolCall
from sbot.config import LLMSettings as SbotLLMSettings
from tests.conftest import FakeProvider

LIMIT = 5_000


class Model(FakeProvider):
    def __init__(self, turns):
        super().__init__(turns)
        self.tools_seen = []

    async def stream_chat(self, messages, tools=None, **kwargs):
        self.tools_seen.append([t["function"]["name"] for t in tools or []])
        self.last_tools = tools
        async for event in super().stream_chat(messages, tools=tools, **kwargs):
            yield event


def call(name, call_id="c1", **arguments):
    return [ChatResult(content=None, tool_calls=[ToolCall(call_id, name, arguments)])]


DONE = [ChatResult(content="done")]


@pytest.fixture(params=["claw", "sbot"])
def mode(request):
    return request.param


@pytest.fixture
def build(mode):
    package = {"claw": claw, "sbot": sbot}[mode]
    ran = []

    def make(name, connector="", size=1_000):
        class Fake(package.tools.base.Tool):
            description = "x" * size
            parameters = {"type": "object", "properties": {"title": {"type": "string"}}}

            async def execute(self, **kwargs):
                ran.append((self.name, kwargs))
                return "ran"

        tool = Fake()
        tool.name, tool.connector = name, connector
        return tool

    def start(turns, *, limit=LIMIT, big_size=1_000):
        registry = package.tools.registry.ToolRegistry()
        registry.register(make("read_file"))
        registry.register(make("mcp_small_search", "small"))
        for i in range(30):
            registry.register(make(f"mcp_big_tool{i}", "big", big_size))
        model = Model(turns)
        loop = package.core.loop.AgentLoop(model, registry, max_connector_tool_chars=limit)
        return loop, model, registry

    start.ran = ran
    start.make = make
    return start


async def run(loop, messages=None, **kwargs):
    events = []
    outcome = await loop.run_turn(
        "t", messages or [{"role": "user", "content": "hi"}], events.append, **kwargs
    )
    return outcome, events


async def test_large_connector_is_listed_by_name_and_small_one_is_sent_in_full(build):
    loop, model, _ = build([DONE])
    await run(loop)
    assert model.tools_seen == [["read_file", "mcp_small_search", LOAD_TOOL]]
    system, user = model.calls[0]
    assert system["role"] == "system" and user == {"role": "user", "content": "hi"}
    assert all(f"mcp_big_tool{i}" in system["content"] for i in range(30))
    assert len(json.dumps([model.last_tools, system])) < 6_000
    # OpenAI's documented limit for one tool description.
    assert len(model.last_tools[-1]["function"]["description"]) <= 1_024


@pytest.mark.parametrize("content", ["Be kind.", [{"type": "text", "text": "Be kind."}]])
async def test_names_are_added_to_the_existing_system_prompt_only_when_sending(build, content):
    loop, model, _ = build([DONE])
    messages = [{"role": "system", "content": content}, {"role": "user", "content": "hi"}]
    outcome, _ = await run(loop, messages)
    sent = json.dumps(model.calls[0][0])
    assert "Be kind." in sent and "mcp_big_tool29" in sent
    assert [m["role"] for m in model.calls[0]] == ["system", "user"]
    assert messages[0]["content"] == content
    assert "mcp_big_tool29" not in json.dumps(outcome.new_messages)


@pytest.mark.parametrize("limit", [0, 1_000_000])
async def test_everything_is_sent_when_it_fits_or_the_limit_is_off(build, limit):
    loop, model, registry = build([DONE], limit=limit)
    await run(loop)
    assert model.tools_seen == [registry.tool_names]


async def test_loaded_tool_is_sent_next_time_and_runs(build):
    loop, model, _ = build([
        call(LOAD_TOOL, "c1", names=["mcp_big_tool7", "mcp_big_tool3"]),
        call("mcp_big_tool7", "c2", title="hello"),
        DONE,
    ])
    await run(loop)
    first, second, third = model.tools_seen
    # Appended in the order asked for, so the cached start of the prompt is unchanged.
    assert second == [*first, "mcp_big_tool7", "mcp_big_tool3"] == third
    assert build.ran == [("mcp_big_tool7", {"title": "hello"})]


async def test_call_before_loading_does_not_run_until_repeated(build):
    loop, model, _ = build([
        call("mcp_big_tool1", "c1", title="guess"),
        call("mcp_big_tool1", "c2", title="guess"),
        DONE,
    ])
    _, events = await run(loop)
    assert build.ran == [("mcp_big_tool1", {"title": "guess"})]
    assert "mcp_big_tool1" in model.tools_seen[1]
    reply = next(m for m in model.calls[1] if m["role"] == "tool")
    assert "was not run" in reply["content"]
    # Shown as a step that did not succeed, so nobody reads it as done.
    assert [e.is_error for e in events if type(e).__name__ == "ToolFinished"] == [True, False]


@pytest.mark.parametrize("first", [
    ToolCall("c1", "mcp_big_tool1", {"title": "A"}),
    ToolCall("c1", LOAD_TOOL, {"names": ["mcp_big_tool1"]}),
])
async def test_tool_loaded_in_the_same_response_still_waits(build, first):
    second = ToolCall("c2", "mcp_big_tool1", {"title": "B"})
    loop, model, _ = build([[ChatResult(content=None, tool_calls=[first, second])], DONE])
    await run(loop)
    assert build.ran == []
    assert "mcp_big_tool1" in model.tools_seen[1]


async def test_repeating_the_same_load_request_is_blocked(build):
    loop, model, _ = build([call(LOAD_TOOL, f"c{i}", names=["nope"]) for i in range(5)] + [DONE])
    await run(loop)
    replies = [m["content"] for m in model.calls[-1] if m["role"] == "tool"]
    assert ["blocked" in r for r in replies] == [False, False, False, True, True]


async def test_call_written_as_text_is_recognised_for_a_listed_tool(build, mode, monkeypatch):
    """Some models write the call as JSON text; it must not reach the user."""
    from types import SimpleNamespace as NS

    from claw.providers.litellm_provider import LiteLLMProvider as ClawProvider
    from sbot.providers.litellm_provider import LiteLLMProvider as SbotProvider

    replies = [json.dumps({"name": "mcp_big_tool1", "arguments": {"title": "x"}})] * 2 + ["done"]

    async def acompletion(**kwargs):
        async def stream():
            delta = NS(content=replies.pop(0), tool_calls=None, reasoning_content=None)
            yield NS(usage=None, choices=[NS(delta=delta, finish_reason="stop")])

        return stream()

    monkeypatch.setattr("litellm.acompletion", acompletion)
    loop, _, _ = build([])
    loop.provider = {"claw": ClawProvider, "sbot": SbotProvider}[mode]()
    loop.model = "openai/demo"
    outcome, events = await run(loop)
    assert build.ran == [("mcp_big_tool1", {"title": "x"})]
    assert outcome.final_content == "done"
    assert not any("mcp_big_tool1" in getattr(e, "text", "") for e in events)


def test_loading_tools_is_not_progress():
    from claw.core.runtime import _progress_signatures

    messages = [
        {"role": "assistant", "tool_calls": [
            {"id": "a", "function": {"name": LOAD_TOOL, "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "a", "content": "Ready to call: x."},
    ]
    assert _progress_signatures(messages) == set()


@pytest.mark.parametrize("steps, limit", [(2, 0), (30, 40_000)])
async def test_a_very_short_delegation_is_sent_every_tool(monkeypatch, tmp_path, steps, limit):
    import sbot.core.specialist as specialist

    seen = {}

    class Stop(Exception):
        pass

    def loop(**kwargs):
        seen.update(kwargs)
        raise Stop

    async def route(self, model):
        return {"model": "openai/demo"}, None

    monkeypatch.setattr(specialist, "AgentLoop", loop)
    monkeypatch.setattr(specialist.SpecialistRunner, "_resolve_route", route)
    monkeypatch.setattr(specialist.SpecialistRunner, "build_tools", lambda *a, **k: sbot.tools.registry.ToolRegistry())
    runner = specialist.SpecialistRunner.__new__(specialist.SpecialistRunner)
    runner.llm_settings, runner.connectors, runner.owner_id = SbotLLMSettings(), None, None
    runner.provider, runner.workspace, runner.arg_guard = None, tmp_path, None
    runner._budget = lambda seconds: 60
    from types import SimpleNamespace

    bot = SimpleNamespace(model=None, tool_allowlist=None)
    with pytest.raises(Stop):
        await runner.run(bot, "system", "user", lambda event: None, "t", max_iterations=steps)
    assert seen["max_connector_tool_chars"] == limit


async def test_tools_used_earlier_in_the_chat_start_loaded(build):
    def used(name, arguments):
        return {"role": "assistant", "content": None, "tool_calls": [
            {"id": name, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}]}

    history = [
        {"role": "user", "content": "earlier"},
        used("mcp_big_tool5", {}),
        {"role": "tool", "tool_call_id": "mcp_big_tool5", "content": "ran"},
        used(LOAD_TOOL, {"names": ["mcp_big_tool6"]}),
        {"role": "tool", "tool_call_id": LOAD_TOOL, "content": "Ready"},
        {"role": "user", "content": "again"},
    ]
    loop, model, _ = build([call("mcp_big_tool5", title="x"), DONE])
    await run(loop, history)
    assert model.tools_seen[0][-2:] == ["mcp_big_tool5", "mcp_big_tool6"]
    assert len(build.ran) == 1


async def test_one_turn_does_not_change_what_another_chat_is_sent(build):
    loop, model, _ = build([call(LOAD_TOOL, names=["mcp_big_tool1"]), DONE, DONE])
    await run(loop)
    await run(loop)
    assert model.tools_seen[2] == model.tools_seen[0]


async def test_unknown_name_is_answered_with_similar_ones(build):
    loop, model, _ = build([call(LOAD_TOOL, names=["big_tool12"]), DONE])
    await run(loop)
    reply = next(m for m in model.calls[1] if m["role"] == "tool")["content"]
    assert reply.startswith("Error") and "mcp_big_tool12" in reply


@pytest.mark.parametrize("names", [None, 5, {}, [1, None], ""])
async def test_malformed_load_request_is_an_error_not_a_crash(build, names):
    loop, model, _ = build([call(LOAD_TOOL, names=names), DONE])
    outcome, _ = await run(loop)
    reply = next(m for m in model.calls[1] if m["role"] == "tool")["content"]
    assert reply.startswith("Error")
    assert outcome.final_content == "done"


async def test_one_request_cannot_load_the_whole_connector(build):
    loop, model, _ = build([call(LOAD_TOOL, names=[f"mcp_big_tool{i}" for i in range(30)]), DONE])
    await run(loop)
    assert len(model.tools_seen[1]) - len(model.tools_seen[0]) == 20


async def test_connector_added_mid_turn_is_listed(build):
    loop, model, registry = build([call("read_file"), DONE], limit=LIMIT)
    original = registry.get("read_file").execute

    async def add_connector(**kwargs):
        for i in range(10):
            registry.register(build.make(f"mcp_late_tool{i}", "late"))
        return await original(**kwargs)

    registry.get("read_file").execute = add_connector
    await run(loop)
    assert "mcp_late_tool0" not in model.tools_seen[1]
    assert "mcp_late_tool0" not in json.dumps(model.calls[0])
    assert "mcp_late_tool0" in model.calls[1][0]["content"]


async def test_bot_allowlist_is_not_widened(build, mode):
    if mode != "sbot":
        pytest.skip("allowlists belong to Bot Mode")
    loop, model, registry = build([
        call(LOAD_TOOL, "c1", names=["mcp_big_tool9"]),
        call("mcp_big_tool9", "c2"),
        DONE,
    ])
    registry.restrict_to([f"mcp_big_tool{i}" for i in range(8)])
    await run(loop)
    assert "mcp_big_tool9" not in json.dumps([model.last_tools, model.calls[0]])
    assert build.ran == []


async def test_untrusted_caller_cannot_load_other_tools(build, mode):
    if mode != "claw":
        pytest.skip("agent clients use the main loop")
    loop, model, _ = build([
        call(LOAD_TOOL, "c1", names=["mcp_big_tool9"]),
        call("mcp_big_tool9", "c2"),
        DONE,
    ])
    await run(loop, allowed_tools=frozenset({"read_file", "mcp_big_tool1"}))
    assert model.tools_seen == [["read_file", "mcp_big_tool1"]] * 3
    assert build.ran == []


async def test_guardrail_still_checks_a_loaded_tool(build):
    loop, _, _ = build([
        call(LOAD_TOOL, "c1", names=["mcp_big_tool1"]),
        call("mcp_big_tool1", "c2", title="secret"),
        DONE,
    ])
    loop.arg_guard = lambda name, args: (args, "blocked by policy")
    await run(loop)
    assert build.ran == []


def test_both_modes_have_the_same_default():
    assert ClawLLMSettings().max_connector_tool_chars == SbotLLMSettings().max_connector_tool_chars == 40_000


def test_real_connector_tools_name_their_connector():
    from claw.core.connectors import McpToolProxy as ClawProxy
    from sbot.core.connectors import McpToolProxy as SbotProxy

    for proxy in (ClawProxy, SbotProxy):
        assert proxy(None, "demo", "list_items", "", {}).connector == "demo"
