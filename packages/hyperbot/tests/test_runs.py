from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel

from hyperbot import (
    Atlas,
    BrowserAction,
    Computer,
    Denied,
    Operation,
    ProjectTeam,
    Role,
    Routine,
    Routines,
    Signal,
    Stage,
    Stale,
    Workflow,
    edit_files,
)


async def test_pause_keeps_event_and_dispatches_once(a, allow, now):
    async def report(turn):
        return turn.task.run.evidence

    async with Atlas(authorize=allow, clock=lambda: now[0], harness=report, verifier=allow) as agent:
        jobs = Routines(storage=agent.storage, authorize=allow, clock=agent.clock)
        row = await jobs.propose(a, Routine(kind="event", source="news", goal="read it"))
        key = row["id"]
        await jobs.manage(a, key, "confirm", signature=row["signature"])
        signal = Signal(id="event1", topic="news", text="42")
        assert await jobs.publish(a, signal) == 1
        await jobs.manage(a, key, "pause")
        assert not await jobs.tick(a, engine=agent.runs)
        await jobs.manage(a, key, "resume")
        assert await jobs.publish(a, signal) == 0
        task = await jobs.tick(a, engine=agent.runs)
        assert task.run.event == "event1"
        await jobs.manage(a, key, "pause")
        assert (await agent.get(a, task.id)).status == "paused"
        await jobs.manage(a, key, "resume")
        done = await agent.tick(a, task.id)
        assert done.result == "42"
        assert not await jobs.tick(a, engine=agent.runs)
        assert await agent.runs.result(a, task.id) == "42"
        assert len(await agent.messages(a)) == 1


async def test_workflow_approval_survives_restart(a, allow, now, tmp_path):
    from hyperbot import SQLiteStore

    calls = []

    async def answer(messages, info):
        calls.append(str(messages))
        return ModelResponse(parts=[TextPart(f"response{len(calls)}")])

    async with SQLiteStore(tmp_path) as store:
        team = ProjectTeam(storage=store, authorize=allow)
        await team.assign(a, "p", Role(name="r", brief="review"))

        def make():
            return Atlas(
                authorize=allow,
                storage=store,
                model=FunctionModel(answer),
                verifier=allow,
                clock=lambda: now[0],
            )

        agent = make()
        spec = Workflow(
            name="weekly",
            project="p",
            stages=[
                Stage(instruction="start"),
                Stage(instruction="review", member="r", approval=True),
                Stage(instruction="skip", when_contains="zzz"),
            ],
            acceptance="report",
        )
        row = await agent.runs.draft(a, spec)
        with pytest.raises(Denied):
            await agent.runs.schedule(a, "example", "task", workflow=row["id"])
        await agent.runs.decide(a, row["id"], row["version"], True)
        await agent.runs.schedule(a, "example", "task", workflow=row["id"])
        assert (await agent.tick(a, "example")).status == "waiting"
        agent = make()
        await agent.answer(a, "example", {"step_1": "批准"})
        done = await agent.tick(a, "example")
        assert len(calls) == 2 and "response1" in calls[-1]
        assert done.result == "response2"
        assert len((await agent.runs.artifacts(a))[0]["steps"]) == 3
        await team.assign(a, "p", Role(name="r", brief="different"))
        with pytest.raises(Denied):
            await agent.runs.schedule(a, "new", "task", workflow=row["id"])


async def test_desktop_stale_approval_and_browser_scope(a, allow):
    async with Computer(authorize=allow) as computer:

        async def run(job):
            await computer.execute(a, job["id"], signature=job["signature"], mode="once", handler=edit_files)

        first, stale = [
            await computer.propose(a, Operation(kind="files", payload="write notes.txt " + x))
            for x in ("one", "two")
        ]
        await run(first)
        with pytest.raises(Stale):
            await run(stale)
        assert await computer.files(a) == {"notes.txt": "one"}
        with pytest.raises(Denied):
            await run(await computer.propose(a, Operation(kind="files", payload="write ../outside data")))
    page = AsyncMock()
    page.url = "https://example.org/"
    with pytest.raises(Denied):
        await BrowserAction(action="click", url=page.url, target="Yes").perform(
            page, ["https://elsewhere.org"]
        )
    page.get_by_text.assert_not_called()


def test_calendar_weekend():
    friday = datetime(2026, 12, 18, 0, 0, tzinfo=UTC).timestamp()
    spec = Routine(kind="interval", goal="morning", at=480, weekdays=True)
    assert spec.next_due(friday) == friday + 3 * 86400


async def test_exact_approval_and_no_replay(a, allow):
    from pydantic_ai.messages import ToolCallPart

    from hyperbot import Conflict

    effects = []
    targets = iter(["first", "changed", "changed", "changed"])

    async def command(messages, info):
        return ModelResponse(parts=[ToolCallPart("publish", {"target": next(targets)})])

    async def hosted(turn):
        async def publish(target: str) -> str:
            args = {"target": target}
            turn.approve_effect("publish", args, sensitive=lambda x: False)
            await turn.reserve_effect("publish", args)
            effects.append(target)
            await turn.confirm_effect("publish", args, True)
            return "ok"

        result = await turn.run_agent(
            FunctionModel(command), "publish", instructions="test", deps=None, tools=[publish]
        )
        return result.output if result else None

    async with Atlas(authorize=allow, harness=hosted, verifier=allow) as agent:
        await agent.submit(a, "job", "send")
        first = await agent.tick(a, "job")
        key = first.questions[0].id
        assert key.startswith("action_") and not effects
        with pytest.raises(Conflict):
            await agent.answer(a, "job", {key: "yes"})
        await agent.answer(a, "job", {key: "批准"})
        second = await agent.tick(a, "job")
        assert not effects and second.questions[0].id != key
        await agent.answer(a, "job", {second.questions[0].id: "批准"})
        assert (await agent.tick(a, "job")).status == "blocked"
        assert effects == ["changed"]
        (receipt,) = (await agent.trace(a, "job"))["receipts"].values()
        assert receipt["status"] == "succeeded"


async def test_event_backpressure_and_clock_limit(a, allow, now):
    from hyperbot import EventQueueFull

    async with Routines(authorize=allow, clock=lambda: now[0]) as jobs:
        row = await jobs.propose(a, Routine(kind="event", goal="digest", source="x"))
        await jobs.manage(a, row["id"], "confirm", signature=row["signature"])
        for n in range(16):
            await jobs.publish(a, Signal(id=str(n), topic="x", text="e"))
        with pytest.raises(EventQueueFull):
            await jobs.publish(a, Signal(id="full", topic="x", text="e"))
        assert len((await jobs.list(a))[0]["events"]) == 16


async def test_daily_meter(a, allow, now):
    async def answer(messages, info):
        return ModelResponse(parts=[TextPart("complete")])

    async with Atlas(
        authorize=allow, clock=lambda: now[0], model=FunctionModel(answer), verifier=allow
    ) as agent:
        agent.daily_limit = 1
        for i in range(2):
            await agent.runs.schedule(a, str(i), "test", origin="background")
            task = await agent.tick(a, str(i))
            assert task.status == ("blocked" if i else "completed")
        now[0] += 65000
        await agent.resume(a, "1")
        assert (await agent.tick(a, "1")).status == "completed"


async def test_authorized_snapshot_frozen_and_revocation_stops_resume(a, allow, now):
    reader = AsyncMock(return_value="new data")

    async def answer(messages, info):
        assert "new data" in str(messages)
        return ModelResponse(parts=[TextPart("answer")])

    async with Atlas(
        authorize=allow,
        clock=lambda: now[0],
        source_reader=reader,
        model=FunctionModel(answer),
        verifier=allow,
    ) as agent:
        pc = Computer(storage=agent.storage, authorize=allow, clock=agent.clock)
        row = await pc.propose(a, Operation(kind="page", payload="https://example.org/"))
        await pc.execute(
            a, row["id"], signature=row["signature"], mode="remember", handler=lambda _: "old data"
        )
        spec = Workflow(
            name="collect",
            stages=[Stage(instruction="read"), Stage(instruction="review", approval=True)],
            sources=[row["id"]],
            acceptance="checked",
        )
        flow = await agent.runs.draft(a, spec)
        await agent.runs.decide(a, flow["id"], flow["version"], True)
        now[0] += 90
        for key in ("keep", "revoke"):
            await agent.runs.schedule(a, key, "review", workflow=flow["id"])
            assert (await agent.tick(a, key)).status == "waiting"
            if key == "revoke":
                await pc.revoke(a, row["id"])
            await agent.answer(a, key, {"step_1": "批准"})
            assert (await agent.tick(a, key)).status == ("completed" if key == "keep" else "blocked")
        assert reader.await_count == 2
        assert len(await agent.runs.artifacts(a)) == 1


def _mailbox_capabilities(with_members):
    from pydantic_ai import Agent
    from pydantic_ai_harness import SubAgent

    from hyperbot.atlas.delegation import BufferedModel, controlled_members

    capabilities = []
    if with_members:

        async def local(messages, info):
            return ModelResponse(parts=[TextPart("brief ready")])

        analyst = Agent(BufferedModel(FunctionModel(local)), name="analyst")
        capabilities.append(
            controlled_members([SubAgent(analyst, name="analyst", description="draft", read_only=True)])
        )

    return capabilities


@pytest.mark.parametrize("with_members", [False, True])
async def test_mailbox_fanout_wakeup_and_role_context(a, allow, with_members):
    from pydantic_ai.messages import ToolCallPart, ToolReturnPart

    seen = []

    async def hosted(turn):
        turn.enable_project_delegation(sensitive=lambda _: False)
        if turn.task.run.caller:
            assert turn.project_parent() is None
            seen.append(turn.task.run.bot)
            return "checked " + turn.task.run.bot

        capabilities = _mailbox_capabilities(with_members)
        attempted_mixed = False

        async def model(messages, info):
            nonlocal attempted_mixed
            tools = [t for t in info.function_tools if t.name == "delegate_task"]
            assert len(tools) == 1
            assert all(t.name != "ask_bot" for t in info.function_tools)
            props = tools[0].parameters_json_schema["properties"]
            assert {"project", "jobs"} <= set(props)
            assert ("agent_name" in props) == with_members
            if not turn.row.get("replies"):
                if not attempted_mixed:
                    attempted_mixed = True
                    mixed = {
                        "agent_name": "analyst",
                        "task": "draft",
                        "project": "team",
                        "jobs": {"a": "bad"},
                    }
                    return ModelResponse(parts=[ToolCallPart("delegate_task", mixed)])
                assert any(
                    isinstance(part, ToolReturnPart) and part.retry and part.retry.cause == "validation_error"
                    for m in messages
                    for part in m.parts
                )
                if with_members and "brief ready" not in str(messages):
                    return ModelResponse(
                        parts=[ToolCallPart("delegate_task", {"agent_name": "analyst", "task": "draft"})]
                    )
                return ModelResponse(
                    parts=[
                        ToolCallPart(
                            "delegate_task", {"project": "team", "jobs": {"a": "check a", "b": "check b"}}
                        )
                    ]
                )
            return ModelResponse(parts=[TextPart("complete")])

        result = await turn.run_agent(
            FunctionModel(model), "test", instructions="test", deps=None, capabilities=capabilities
        )
        return result.output if result else None

    async with Atlas(authorize=allow, harness=hosted, verifier=allow, members={"analyst": None}) as agent:
        team = ProjectTeam(storage=agent.storage, authorize=allow)
        for member in ("a", "b"):
            await team.assign(a, "team", Role(name=member, brief="verify"))
        await agent.runs.schedule(a, "root", "test", origin="background", scopes=["team"])
        parent = await agent.tick(a, "root")
        assert parent.status == "paused", parent.reason
        assert parent.questions == []
        if with_members:
            assert [x["summary"] for x in parent.history] == ["brief ready"]
        for member in ("a", "b"):
            assert (await agent.get(a, "root")).status == "paused"
            (item,) = await agent.runs.mailbox(a, "team", member)
            await agent.tick(a, item.id)
        assert sorted(seen) == ["a", "b"]
        assert (await agent.tick(a, "root")).status == "completed"


async def test_library_revisions_and_stale_publish(a, allow):
    from hyperbot import Library, Product

    async with Library(authorize=allow) as store:
        first = await store.save(a, Product(kind="page", name="weekly", content="first"))
        key = first["id"]
        await store.save(a, Product(kind="page", name="weekly", content="second"), key=key, expected=1)
        with pytest.raises(Stale):
            await store.delete(a, key, 1)
        assert (await store.rollback(a, key, 1, 2))["content"] == "first"
        assert (await store.get(a, key))["version"] == 3


async def test_held_out_replay_promotion_and_rollback(a, allow):
    from hyperbot import Conflict, Experiments

    async def hosted(turn):
        return "result " + turn.task.objective

    async with Atlas(authorize=allow, harness=hosted, verifier=allow) as agent:
        lab = Experiments(storage=agent.storage, authorize=allow)
        for key in ("demo", "one", "two"):
            await agent.runs.schedule(a, key, key, origin="background")
            assert (await agent.tick(a, key)).status == "completed"
        spec = Workflow(name="example", acceptance="pass", stages=[Stage(instruction="summarize")])
        old = await agent.runs.draft(a, spec)
        await agent.runs.decide(a, old["id"], old["version"], True)
        new = (await agent.runs.draft(a, spec, example="demo"))["id"]

        async def generate(data):
            assert "baseline" not in data
            return "result " + data["goal"]

        with pytest.raises(Conflict):
            await lab.replay(a, new, ["demo"], generate=generate, judge=allow)
        with pytest.raises(Denied):
            await lab.replay(
                a, new, ["one", "two"], generate=lambda d: "ok" if d["goal"] == "one" else "", judge=allow
            )
        assert not (await agent.runs.workflows(a))[new].get("trials")
        await lab.replay(a, new, ["one"], generate=generate, judge=allow)
        with pytest.raises(Denied):
            await lab.promote(a, new, old["id"])
        await lab.replay(a, new, ["two"], generate=generate, judge=allow)
        await lab.promote(a, new, old["id"])
        assert (await agent.runs.workflows(a))[new]["active"]
        await lab.promote(a, old["id"], new, rollback=True)
        assert (await agent.runs.workflows(a))[old["id"]]["active"]


async def test_connector_expiry_and_owner_grant(a, allow, now):
    async with Computer(authorize=allow, clock=lambda: now[0]) as pc:
        await pc.allow_read(a, "calendar", "target", days=1)
        assert await pc.permits_read(a, "calendar", "target")
        assert not await pc.permits_read(a, "calendar", "changed")
        now[0] += 86400
        assert not await pc.permits_read(a, "calendar", "target")
