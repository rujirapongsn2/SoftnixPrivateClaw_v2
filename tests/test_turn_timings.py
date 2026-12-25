"""Where a turn's time went: recorded per phase, and never blamed on the wrong one."""

import asyncio

from sqlalchemy import select

from claw.core.loop import AgentLoop
from claw.core.turn_context import TurnTimings
from claw.db.models import UsageRecord
from claw.db.stores import UsageStore
from claw.providers.base import ChatResult, TextDelta, ToolCall
from claw.tools.base import Tool
from claw.tools.registry import ToolRegistry
from tests.conftest import FakeProvider
from tests.test_runtime import make_runtime

MODEL_S, TOOL_S, CONFIRM_S, SYNC_S = 0.05, 0.12, 0.2, 0.15


class _SlowProvider(FakeProvider):
    async def stream_chat(self, *args, **kwargs):
        await asyncio.sleep(MODEL_S)
        async for event in super().stream_chat(*args, **kwargs):
            yield event


class _SlowTool(Tool):
    name = "exec"
    description = "slow"
    parameters = {"type": "object", "properties": {}}

    async def execute(self, **_):
        await asyncio.sleep(TOOL_S)
        return "ok"


def _turns():
    return [
        [ChatResult(content="", tool_calls=[ToolCall(id="c1", name="exec", arguments={})])],
        [TextDelta(text="done"), ChatResult(content="done")],
    ]


async def test_model_tool_and_confirmation_time_are_kept_apart():
    tools = ToolRegistry()
    tools.register(_SlowTool())

    async def confirm(*_):
        await asyncio.sleep(CONFIRM_S)
        return True

    timings = TurnTimings()
    outcome = await AgentLoop(_SlowProvider(_turns()), tools).run_turn(
        "t", [{"role": "user", "content": "go"}], lambda _: None,
        permission_mode="ask", confirm=confirm, timings=timings,
    )

    assert outcome.final_content == "done"
    # Two model rounds; a slow approval must not read as a slow tool or model.
    assert 2 * MODEL_S * 1000 - 5 <= timings.model_ms < CONFIRM_S * 1000
    assert TOOL_S * 1000 - 5 <= timings.tool_ms < CONFIRM_S * 1000
    assert timings.confirm_ms >= CONFIRM_S * 1000 - 5


async def test_the_wait_before_the_loop_is_recorded_on_the_usage_row(stores, db_factory, tmp_path, monkeypatch):
    runtime = make_runtime(
        stores, _SlowProvider([_turns()[1]]), tmp_path, usage=UsageStore(db_factory, is_postgres=False)
    )

    async def slow_sync(user_id, tools):
        await asyncio.sleep(SYNC_S)

    monkeypatch.setattr(runtime, "_sync_connectors", slow_sync)
    user = await stores["users"].get_or_create_by_email("t@x.io")
    session = await stores["sessions"].create(user.id)
    await runtime.handle_message(user.id, session.id, "hello")
    await runtime.drain()

    async with db_factory() as db:
        row = (await db.scalars(select(UsageRecord).where(UsageRecord.counts_as_turn))).one()
    assert row.connector_sync_ms >= SYNC_S * 1000 - 5
    assert row.setup_ms >= row.connector_sync_ms
    assert row.model_ms >= MODEL_S * 1000 - 5
