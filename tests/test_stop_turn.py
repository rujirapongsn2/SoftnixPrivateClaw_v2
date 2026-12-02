import asyncio

from claw.i18n import t
from tests.conftest import FakeProvider, text_turn
from tests.test_runtime import make_runtime

HANG = "hang"


class HangingProvider(FakeProvider):
    """A scripted turn of HANG streams nothing until it is cancelled."""

    def __init__(self, turns):
        super().__init__(turns)
        self.hanging = asyncio.Event()

    async def stream_chat(self, messages, *args, **kwargs):
        if self.turns and self.turns[0] == HANG:
            self.turns.pop(0)
            self.hanging.set()
            await asyncio.Event().wait()
        async for event in super().stream_chat(messages, *args, **kwargs):
            yield event


async def _setup(stores, tmp_path, turns):
    provider = HangingProvider(turns)
    runtime = make_runtime(stores, provider, tmp_path)
    user = await stores["users"].get_or_create_by_email("stop@x.y")
    session = await stores["sessions"].create(user.id)
    return provider, runtime, user, session


async def _roles_and_text(stores, session_id):
    return [(m["role"], m["content"]) for m in await stores["messages"].recent(session_id)]


async def _collect(runtime, session_id, received, until):
    async with runtime.bus.subscribe(session_id) as queue:
        while True:
            event = (await queue.get()).to_dict()
            received.append(event)
            if until(event):
                return


async def test_stop_ends_the_running_turn_and_tells_the_next_one(stores, tmp_path):
    provider, runtime, user, session = await _setup(stores, tmp_path, [HANG])
    received: list[dict] = []
    listener = asyncio.create_task(
        _collect(runtime, session.id, received, lambda e: e["type"] == "turn_completed")
    )
    await asyncio.sleep(0)
    turn = asyncio.create_task(runtime.handle_message(user.id, session.id, "check One"))
    await asyncio.wait_for(provider.hanging.wait(), 2)

    assert await runtime.stop_turns(session.id) == 1

    stopped = t("turn.stopped", "en")
    assert await asyncio.wait_for(turn, 2) == stopped
    await asyncio.wait_for(listener, 2)
    assert received[-1]["content"] == stopped
    assert await _roles_and_text(stores, session.id) == [("user", "check One"), ("assistant", stopped)]
    assert session.id not in runtime.active_sessions()
    assert runtime._turn_tasks == {} and runtime._stop_requested == set()


async def test_message_after_a_stop_is_stored_after_the_note(stores, tmp_path):
    provider, runtime, user, session = await _setup(stores, tmp_path, [HANG, text_turn("no meetings today")])
    first = asyncio.create_task(runtime.handle_message(user.id, session.id, "check One"))
    await asyncio.wait_for(provider.hanging.wait(), 2)

    await runtime.stop_turns(session.id)
    assert first.done()
    answer = await runtime.handle_message(user.id, session.id, "check my calendar instead")

    assert answer == "no meetings today"
    assert [role for role, _ in await _roles_and_text(stores, session.id)] == [
        "user", "assistant", "user", "assistant",
    ]


async def test_stop_also_drops_a_queued_turn_without_a_second_note(stores, tmp_path):
    provider, runtime, user, session = await _setup(stores, tmp_path, [HANG, text_turn("unused")])
    running = asyncio.create_task(runtime.handle_message(user.id, session.id, "one"))
    await asyncio.wait_for(provider.hanging.wait(), 2)
    queued = asyncio.create_task(runtime.handle_message(user.id, session.id, "two"))
    await asyncio.sleep(0.05)

    assert await runtime.stop_turns(session.id) == 2

    await asyncio.wait_for(asyncio.gather(running, queued), 2)
    stopped = t("turn.stopped", "en")
    assert await _roles_and_text(stores, session.id) == [("user", "one"), ("assistant", stopped)]


async def test_stopping_twice_still_records_one_note(stores, tmp_path):
    provider, runtime, user, session = await _setup(stores, tmp_path, [HANG])
    turn = asyncio.create_task(runtime.handle_message(user.id, session.id, "one"))
    await asyncio.wait_for(provider.hanging.wait(), 2)

    await asyncio.gather(runtime.stop_turns(session.id), runtime.stop_turns(session.id))

    await asyncio.wait_for(turn, 2)
    assert [role for role, _ in await _roles_and_text(stores, session.id)] == ["user", "assistant"]


async def test_shutdown_cancel_is_not_mistaken_for_a_stop(stores, tmp_path):
    provider, runtime, user, session = await _setup(stores, tmp_path, [HANG])
    turn = asyncio.create_task(runtime.handle_message(user.id, session.id, "one"))
    await asyncio.wait_for(provider.hanging.wait(), 2)

    turn.cancel()

    try:
        await asyncio.wait_for(turn, 2)
        raise AssertionError("expected the cancellation to propagate")
    except asyncio.CancelledError:
        pass
    assert [role for role, _ in await _roles_and_text(stores, session.id)] == ["user"]


async def test_stop_with_nothing_running_is_a_no_op(stores, tmp_path):
    _, runtime, _, session = await _setup(stores, tmp_path, [])
    assert await runtime.stop_turns(session.id) == 0


async def test_a_pending_confirmation_is_closed_when_its_turn_stops(stores, tmp_path):
    _, runtime, _, session = await _setup(stores, tmp_path, [])
    received: list[dict] = []
    listener = asyncio.create_task(
        _collect(runtime, session.id, received, lambda e: e["type"] == "tool_confirm_resolved")
    )
    await asyncio.sleep(0)
    waiting = asyncio.create_task(runtime.request_confirmation(session.id, "turn1", "send_email", "{}"))
    await asyncio.sleep(0.01)
    assert runtime.pending_confirmations(session.id)

    waiting.cancel()

    await asyncio.wait_for(listener, 2)
    assert received[-1]["approved"] is False
    assert not runtime.pending_confirmations(session.id)


async def test_note_lands_before_a_turn_that_was_waiting_on_the_session(stores, tmp_path):
    provider, runtime, user, session = await _setup(stores, tmp_path, [HANG, text_turn("from telegram")])
    web = asyncio.create_task(runtime.handle_message(user.id, session.id, "one"))
    await asyncio.wait_for(provider.hanging.wait(), 2)
    other = asyncio.create_task(runtime.handle_message(user.id, session.id, "two", channel="telegram"))
    await asyncio.sleep(0.05)

    assert await runtime.stop_turns(session.id) == 1

    await asyncio.wait_for(asyncio.gather(web, other), 2)
    assert await _roles_and_text(stores, session.id) == [
        ("user", "one"), ("assistant", t("turn.stopped", "en")), ("user", "two"), ("assistant", "from telegram"),
    ]


async def test_stop_after_the_request_commits_still_notes_it(stores, tmp_path, monkeypatch):
    _, runtime, user, session = await _setup(stores, tmp_path, [])
    original = stores["messages"].append
    committed = asyncio.Event()

    async def append_then_stall(session_id, rows, *args, **kwargs):
        seq = await original(session_id, rows, *args, **kwargs)
        if rows and rows[0]["role"] == "user":
            committed.set()
            await asyncio.Event().wait()
        return seq

    monkeypatch.setattr(stores["messages"], "append", append_then_stall)
    turn = asyncio.create_task(runtime.handle_message(user.id, session.id, "one"))
    await asyncio.wait_for(committed.wait(), 2)

    await runtime.stop_turns(session.id)

    await asyncio.wait_for(turn, 2)
    assert await _roles_and_text(stores, session.id) == [("user", "one"), ("assistant", t("turn.stopped", "en"))]


class _Usage:
    def __init__(self):
        self.records = []

    async def record(self, user_id, session_id, model, usage, **kwargs):
        self.records.append((model, usage, kwargs))


async def test_a_stopped_turn_still_counts_against_the_plan(stores, tmp_path):
    provider = HangingProvider([HANG])
    usage = _Usage()
    runtime = make_runtime(stores, provider, tmp_path, usage=usage)
    user = await stores["users"].get_or_create_by_email("bill@x.y")
    session = await stores["sessions"].create(user.id)
    turn = asyncio.create_task(runtime.handle_message(user.id, session.id, "one"))
    await asyncio.wait_for(provider.hanging.wait(), 2)

    await runtime.stop_turns(session.id)
    await asyncio.wait_for(turn, 2)
    await asyncio.sleep(0.05)

    assert [(u, kw.get("count_plan_turn")) for _, u, kw in usage.records] == [({}, True)]


async def test_stop_without_waiting_returns_before_the_turn_ends(stores, tmp_path):
    provider, runtime, user, session = await _setup(stores, tmp_path, [HANG])
    turn = asyncio.create_task(runtime.handle_message(user.id, session.id, "one"))
    await asyncio.wait_for(provider.hanging.wait(), 2)

    assert await runtime.stop_turns(session.id, wait=False) == 1
    assert not turn.done()

    assert await asyncio.wait_for(turn, 2) == t("turn.stopped", "en")

