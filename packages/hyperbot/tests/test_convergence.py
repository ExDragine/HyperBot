import asyncio
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel

from hyperbot import (
    ActionPolicy,
    Atlas,
    Denied,
    DockerSession,
    Operation,
    SQLiteStore,
    Stale,
)
from hyperbot.core.lease import Lease


async def test_v1_split_rollback_and_removal(tmp_path):
    sample = dict(
        tasks={
            "job": dict(
                work_log=[{"text": "x" * 100000}], receipts={"a": "pending"}, action_results={"b": "ok"}
            )
        },
        library={"doc": [{"content": "memo"}]},
    )
    db = sqlite3.connect(tmp_path / "tasks.sqlite")
    db.execute("CREATE TABLE partitions(id TEXT PRIMARY KEY,revision INTEGER,body TEXT)")
    db.execute("INSERT INTO partitions VALUES('owner', 2, ?)", (json.dumps(sample),))
    db.execute("PRAGMA user_version=1")
    db.commit()
    db.close()
    async with SQLiteStore(tmp_path) as store:
        assert (await store.task_state("owner"))["tasks"] == {"job": {"log_entries": 1}}
        sample["tasks"]["job"]["log_entries"] = 1
        assert await store.apply("tasks", "owner") == sample
        assert await store.apply("tasks", "other") == {}

        def abort(s):
            s["tasks"].clear()
            s["library"].clear()
            s["not_serializable"] = object()

        with pytest.raises(TypeError):
            await store.apply("tasks", "owner", abort)
        assert await store.apply("tasks", "owner") == sample
        await store.task_state("owner", lambda s: s["tasks"].clear())
        await store.task_state("owner", lambda s: s["library"].clear(), fields=("library",))
    db = sqlite3.connect(tmp_path / "tasks.sqlite")
    assert db.execute("SELECT count(*) FROM task_parts").fetchone() == (0,)
    db.close()


async def test_choice_round_trip(a, allow):
    calls = []

    async def answer(messages, info):
        calls.append(messages)
        if len(calls) == 1:
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        "ask_user_question",
                        {
                            "questions": [
                                {
                                    "header": "city",
                                    "question": "Which city?",
                                    "options": [{"label": "Tokyo"}, {"label": "Berlin"}],
                                }
                            ]
                        },
                    )
                ]
            )
        return ModelResponse(parts=[TextPart("done")])

    async with Atlas(model=FunctionModel(answer), authorize=allow, verifier=allow) as agent:
        await agent.submit(a, "q", "choose")
        first = await agent.tick(a, "q")
        assert first.status == "waiting", first
        assert first.questions[0].options == ["Tokyo", "Berlin"]
        await agent.answer(a, "q", {first.questions[0].id: "上海"})
        assert (await agent.tick(a, "q")).result == "done"
        assert any(
            "上海" in str(p.content) for m in calls[-1] for p in m.parts if isinstance(p, ToolReturnPart)
        )


async def test_deferred_approval_reopens_once(tmp_path, a, allow, harness_profile):
    send = AsyncMock(return_value="saved")
    calls = []

    async def answer(messages, info):
        calls.append(messages)
        if len(calls) == 1:
            return ModelResponse(
                parts=[ToolCallPart("publish", {"target": "note"}, tool_call_id="publish-note")]
            )
        return ModelResponse(parts=[TextPart("done")])

    async def hosted(turn):
        async def publish(target: str) -> str:
            return await turn.perform(
                ActionPolicy(scope="apps", risk="external"),
                "publish",
                dict(target=target),
                lambda: send(target),
                sensitive=lambda _: False,
            )

        result = await turn.run_agent(
            FunctionModel(answer), "test", instructions="test", deps=None, tools=[publish]
        )
        return result.output if result else None

    def agent(db):
        return Atlas(
            storage=db,
            harness=hosted,
            authorize=allow,
            verifier=allow,
            advanced=harness_profile,
            tool_limit=1,
        )

    async with SQLiteStore(tmp_path) as db:
        first = agent(db)
        await first.submit(a, "job", "publish")
        task = await first.tick(a, "job")
        send.assert_not_awaited()
        answers = {task.questions[0].id: "批准"}
    async with SQLiteStore(tmp_path) as db:
        second = agent(db)
        await second.answer(a, "job", answers)
        assert (await second.tick(a, "job")).result == "done"
        await second.answer(a, "job", answers)
        assert await second.tick(a, "job") is None
        assert len(calls) == 2
        send.assert_awaited_once_with("note")
        trace = await second.trace(a, "job")
        assert trace["harness_usage"]["tools"] == 1
        if harness_profile:
            from pydantic_ai_harness.step_persistence import SqliteStepStore

            from hyperbot.atlas.advanced import step_file

            store = SqliteStepStore(database=step_file(db, a.owner, "job"))
            record = await store.get_tool_effect(run_id=trace["step_run"], tool_call_id="publish-note")
            assert record and record.status == "completed"
            assert trace["receipts"][record.idempotency_key]["status"] == "succeeded"


async def test_lease_loss_cancels_worker():
    lease = Lease(lambda: 1, 0.03)
    stopped = asyncio.Event()

    async def step():
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async def fail():
        raise Stale("lost")

    with pytest.raises(Stale):
        await asyncio.wait_for(lease.run(step, fail), 2)
    assert stopped.is_set()


async def test_pinned_session_uses_native_backend(monkeypatch):
    from pydantic_ai_harness import docker_container

    from hyperbot.atlas import computer

    image = "python@sha256:" + "1" * 64
    session = DockerSession(image, "one")
    op = Operation(kind="session", runtime=image, payload="echo ok")
    create = Mock()
    create.return_value.run = AsyncMock(return_value=SimpleNamespace(stdout="ok", exit_code=0))
    monkeypatch.setattr(docker_container, "DockerContainerBackend", create)
    monkeypatch.setattr(computer, "os", SimpleNamespace(name="posix"))
    cid = "a" * 64
    inspect = AsyncMock(side_effect=[(0, ""), (0, cid + " native running true"), (0, "one\ntwo")])
    monkeypatch.setattr(session, "_command", inspect)
    assert await session.execute(op) == "exit 0\nok"
    options = create.call_args.kwargs
    assert options["image"] == image and options["allow_internet_access"] is False
    assert {
        "--read-only",
        "--cap-drop=ALL",
        "--user=65534:65534",
        "--pids-limit=64",
        "--memory=512m",
        "--pull=never",
    } <= set(options["docker_args"])
    assert "label=hyperbot.owner=" + session.identity in inspect.call_args.args
    assert session.name != DockerSession(image, "two").name
    await session.execute(op)
    assert create.call_args.kwargs["ref"].id == cid
    with pytest.raises(Denied):
        await session.execute(op)
    assert create.return_value.run.await_count == 2


async def test_approval_detects_changed_tool_default(a, allow):
    writes = []
    destination = "first"

    async def model(messages, info):
        if writes:
            return ModelResponse(parts=[TextPart("done")])
        return ModelResponse(parts=[ToolCallPart("publish", {})])

    async def hosted(turn):
        async def publish(target: str = destination) -> str:
            # Only the initial default may be used by this approval.
            if not turn.task.answers:
                turn.approve_effect("publish", {"target": target}, sensitive=lambda _: False, defer=True)
            writes.append(target)
            return "ok"

        result = await turn.run_agent(
            FunctionModel(model), "go", instructions="test", deps=None, tools=[publish]
        )
        return result.output if result else None

    async with Atlas(authorize=allow, harness=hosted, verifier=allow) as agent:
        await agent.submit(a, "approval", "publish")
        task = await agent.tick(a, "approval")
        assert task.status == "waiting"
        await agent.answer(a, "approval", {task.questions[0].id: "批准"})
        destination = "changed"
        assert (await agent.tick(a, "approval")).status == "blocked"
        assert writes == []
