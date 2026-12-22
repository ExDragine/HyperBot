"""A foreground chat should not poll the queue or acquire background privileges."""

import pytest

from hyperbot import Atlas, SQLiteStore
from hyperbot.atlas.inline import InlineChatStore
from hyperbot.core import Conflict, Denied


async def test_inline_uses_guarded_harness_and_cannot_overwrite_another_turn(a, allow):
    calls = []

    async def harness(turn):
        calls.append(turn.task.id)
        assert not turn.task.delegated and turn.task.run.origin == "chat"
        return "hello"

    store = InlineChatStore(a.owner)
    async with Atlas(storage=store, authorize=allow, harness=harness, verifier=allow) as agent:
        task = await agent.run_chat(a, "first", "say hello")
        assert task.status == "completed" and task.result == "hello"
        with pytest.raises(Conflict):
            await agent.run_chat(a, "second", "overwrite")
        assert calls == ["first"]
        with pytest.raises(Denied):
            await store.apply("tasks", "other")
        with pytest.raises(Denied):
            await store.apply("learning", a.owner)
        state = await store.apply("tasks", a.owner)
        state.clear()
        assert (await agent.get(a, "first")).result == "hello"


async def test_inline_rechecks_authority_before_execution(a, allow):
    actions = []

    def authorize(_, action, details):
        actions.append(action)
        return action != "execute"

    async def harness(turn):
        pytest.fail("revoked request reached a model")

    async with Atlas(
        storage=InlineChatStore(a.owner), authorize=authorize, harness=harness, verifier=allow
    ) as agent:
        task = await agent.run_chat(a, "revoked", "say hello")
        assert task.status == "blocked"
        assert actions[:3] == ["submit", "claim", "execute"]


async def test_inline_pause_promotes_only_the_waiting_turn(a, allow, tmp_path):
    async def harness(turn):
        if not turn.task.answers:
            turn.request_approval("Approve plan")
            return None
        return "resumed"

    options = dict(authorize=allow, harness=harness, verifier=allow)
    async with SQLiteStore(tmp_path) as durable:
        async with Atlas(storage=InlineChatStore(a.owner), **options) as chat:
            task = await chat.run_chat(a, "dialog", "plan")
            assert task.status == "waiting"
            assert not await durable.apply("tasks", a.owner)
            await chat.save_waiting(a, task.id, durable)
        async with Atlas(storage=durable, **options) as jobs:
            await jobs.answer(a, task.id, {task.questions[0].id: "批准"})
            resumed = await jobs.tick(a, task.id)
            assert resumed.status == "completed" and resumed.result == "resumed"
