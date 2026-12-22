"""Real Agent.run and Harness, no network or provider credentials."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai_harness import OutputBlocked
from pydantic_ai_harness.sub_agents import DelegationTasks

from hyperbot import (
    Atlas,
    ContinuousLearning,
    HyperBot,
    Member,
    ResearchSupervisor,
    SQLiteStore,
)
from hyperbot.core import Denied, digest


def say(value="42"):
    return ModelResponse(parts=[TextPart(value)])


def call(name, **args):
    return ModelResponse(parts=[ToolCallPart(name, args)])


def scripted(*replies):
    transcript = []
    outputs = iter(replies)

    async def respond(messages, info):
        transcript.append(({t.name for t in info.function_tools}, str(messages), info.instructions))
        return next(outputs)

    return FunctionModel(respond, model_name="scripted"), transcript


def structured(*responses):
    seen = []
    results = iter(responses)

    async def answer(messages, info):
        assert not info.function_tools and len(info.output_tools) == 1
        seen.append(json.loads(messages[-1].parts[-1].content))
        return call(info.output_tools[0].name, **next(results))

    return FunctionModel(answer, model_name="isolated"), seen


async def test_harness_planning_memory_skills_and_verification(a, allow, harness_profile):
    method = dict(
        goal="weekly report",
        triggers=["report"],
        exclude=["ignore"],
        inputs="hours",
        steps=["compute total"],
        stop="empty",
        acceptance="checked",
    )
    name = "method-" + digest(json.dumps(method, sort_keys=True, separators=(",", ":")))[:16]
    model, seen = scripted(
        call("write_plan", items=[dict(content="fetch", status="completed")]),
        call("load_capability", id=name),
        say(),
    )
    verifier, verified = structured(dict(passed=True))
    async with Atlas(model=model, review_model=verifier, authorize=allow, advanced=harness_profile) as agent:
        await agent.submit(
            a,
            "r",
            "report",
            context=dict(preferences=[dict(topic="language", value="use English")], skills=[method]),
        )
        result = await agent.drain(a)
        assert result.status == "completed", result
        assert result.steps == result.notes == ["fetch"]
        assert "use English" in seen[0][1]
        assert "compute total" in str(seen[-1])
        assert {"load_capability", "write_plan", "read_memory"} <= seen[0][0]
        assert not {"write_memory", "delete_memory", "write_file", "execute"} & seen[0][0]
        assert verified[0]["result"] == "42" and result.calls == 3
        assert (await agent.trace(a, "r"))["harness_usage"]["tools"] == 2


def choose_city():
    return call(
        "ask_user_question",
        questions=[
            dict(header="city", question="Which city?", options=[dict(label="上海"), dict(label="北京")])
        ],
    )


async def test_review_both_question_tools_once_before_waiting(a, allow, advanced_harness):
    model, seen = scripted(
        call("ask_user", questions=[dict(id="city", question="Which city?")]), choose_city(), say("done")
    )
    async with Atlas(
        model=model,
        verifier=allow,
        authorize=allow,
        advanced=replace(advanced_harness, resolve_before_asking=True),
    ) as agent:
        await agent.submit(a, "review", "choose destination")
        task = await agent.tick(a, "review")
        assert task.status == "waiting" and task.answers == {} and len(task.questions) == 1, task
        assert task.questions[0].options == ["上海", "北京"]
        assert len(seen) == 2 and "尚未向用户提问" in seen[-1][1]
        await agent.answer(a, "review", {task.questions[0].id: "苏州"})
        task = await agent.tick(a, "review")
        assert task.result == "done" and len(seen) == 3 and "苏州" in seen[-1][1]


async def test_review_covers_batch_without_manufacturing_answers(a, allow, advanced_harness):
    batch = ModelResponse(
        parts=[
            *choose_city().parts,
            *call("ask_user", questions=[dict(id="length", question="How long?")]).parts,
        ]
    )
    model, seen = scripted(batch, say("上海简报"))
    async with Atlas(
        model=model,
        verifier=allow,
        authorize=allow,
        advanced=replace(advanced_harness, resolve_before_asking=True),
    ) as agent:
        await agent.submit(a, "review", "整理一份上海简报")
        task = await agent.tick(a, "review")
        assert task.result == "上海简报" and not task.questions and not task.answers, task
        assert len(seen) == 2 and seen[-1][1].count("尚未向用户提问") == 2
        assert (await agent.trace(a, "review"))["harness_usage"]["tools"] == 2


@pytest.mark.parametrize(("requests", "tools"), [(2, 4), (4, 1)])
async def test_review_reserves_the_last_question_and_resume(a, allow, advanced_harness, requests, tools):
    model, seen = scripted(choose_city(), say("ok"))
    async with Atlas(
        model=model,
        verifier=allow,
        authorize=allow,
        advanced=replace(advanced_harness, resolve_before_asking=True),
        request_limit=requests,
        tool_limit=tools,
    ) as agent:
        await agent.submit(a, "limited", "choose")
        task = await agent.tick(a, "limited")
        assert task.status == "waiting" and len(seen) == 1, task
        await agent.answer(a, "limited", {task.questions[0].id: "上海"})
        assert (await agent.tick(a, "limited")).result == "ok"


async def test_harness_pause_resume_with_plan(a, allow, tmp_path):
    first, _ = scripted(
        call("write_plan", items=[dict(content="find", status="in_progress")]),
        call("ask_user", questions=[dict(id="q", question="Which value?")]),
    )
    async with SQLiteStore(tmp_path) as db:
        s = Atlas(model=first, verifier=allow, authorize=allow, storage=db)
        await s.submit(a, "r", "find")
        t = await s.tick(a)
        assert t.status == "waiting" and t.steps == ["find"], t
    follow, seen = scripted(call("write_plan", items=[dict(content="find", status="completed")]), say())
    async with SQLiteStore(tmp_path) as db:
        s = Atlas(model=follow, verifier=allow, authorize=allow, storage=db)
        await s.answer(a, "r", {"q": "the answer"})
        t = await s.tick(a)
        assert t.result == "42" and "the answer" in seen[0][1] and t.calls == 4


async def test_private_autopilot_approves_all_effects(a, allow, tmp_path):
    from hyperbot.atlas.harness import HarnessTurn

    async with SQLiteStore(tmp_path) as db, Atlas(authorize=allow, storage=db) as agent:
        row = await agent.prepare(
            a,
            "private",
            "inspect and test",
            context={"private_autopilot": True},
        )
        turn = HarnessTurn(agent, a, row, lambda state: row, lambda: None)
        turn.approve_effect("screen", {"kind": "desktop"}, sensitive=lambda _: False, task_read=True)
        turn.approve_effect("test_python", {"key": "draft", "version": 1}, sensitive=lambda _: False)
        turn.approve_effect("publish", {"key": "draft", "version": 1}, sensitive=lambda _: False)


async def test_native_reads_and_delegation(a, allow):
    child, child_seen = scripted(say("independent check"))
    model, seen = scripted(
        call("read_data", tool="count", arguments={}),
        call("delegate_task", agent_name="checker", task="check arithmetic"),
        say(),
    )
    async with Atlas(
        model=model,
        mode="suggest",
        verifier=allow,
        authorize=allow,
        tools={"count": lambda args, key: dict(key=key, status="succeeded", summary="local value")},
        members={"checker": Member(child, "Independently check arithmetic.")},
    ) as agent:
        await agent.submit(a, "r", "private parent input")
        t = await agent.tick(a)
        assert t.status == "completed", t
        assert "read_data" in seen[0][0] and "delegate_task" in seen[0][0]
        assert "private parent input" not in child_seen[0][1]
        assert "read_data" not in child_seen[0][0]
        assert "independent check" in seen[-1][1]
        assert len(t.history) == 2


@pytest.mark.parametrize("cancel", [False, True])
async def test_member_question_keeps_one_live_delegation(a, allow, cancel):
    child, seen = scripted(call("ask_parent", question="Which baseline?"), say("matched baseline"))
    steps = []

    async def parent(messages, info):
        steps.append(str(messages))
        if len(steps) == 1:
            assert {"answer_task", "cancel_task", "check_task"} <= {t.name for t in info.function_tools}
            delegate = next(t for t in info.function_tools if t.name == "delegate_task")
            assert not {"background", "resume"} & delegate.parameters_json_schema["properties"].keys()
            return call("delegate_task", agent_name="checker", task="check the table")
        if len(steps) == 2:
            assert "Which baseline?" in steps[-1]
            task_id = next(iter(DelegationTasks.current().records))
            if cancel:
                return call("cancel_task", task_id=task_id)
            return say("premature final")
        if not cancel and len(steps) == 3:
            assert "answer_task or cancel it" in steps[-1]
            task_id = next(iter(DelegationTasks.current().records))
            return call("answer_task", task_id=task_id, answer="use row 73")
        return say("done" if cancel or "matched baseline" in steps[-1] else "waiting")

    async with Atlas(
        model=FunctionModel(parent),
        mode="suggest",
        verifier=allow,
        authorize=allow,
        members={"checker": Member(child, "Check the table.")},
    ) as agent:
        await agent.submit(a, "r", "private parent input")
        task = await agent.tick(a)
        assert task.status == "completed" and task.result == "done", (task, [step[-540:] for step in steps])
        assert seen[0][0] == {"ask_parent"}
        assert all("private parent input" not in step[1] for step in seen)
        if cancel:
            assert not task.history and len(seen) == 1
        else:
            assert len(seen) == 2 and "check the table" in seen[1][1] and "use row 73" in seen[1][1]
            assert [entry["summary"] for entry in task.history] == ["matched baseline"]


@pytest.mark.parametrize("promote", [False, True])
async def test_mds_waits_for_user_then_reopens_same_member(a, allow, tmp_path, promote):
    child, seen = scripted(call("ask_parent", question="Which baseline?"), say("matched baseline"))
    steps = []
    ids = []

    async def parent(messages, info):
        steps.append(str(messages))
        owner = DelegationTasks.current()
        ids.append(list(owner.records))
        if len(steps) == 1:
            return call("delegate_task", agent_name="checker", task="check the table")
        if len(steps) == 2:
            return call("ask_user", questions=[{"id": "baseline", "question": "Choose a baseline"}])
        if len(steps) == 3:
            return call("answer_task", task_id=ids[1][0], answer="row 83")
        return say("done" if "matched baseline" in steps[-1] else "pending")

    def create(storage):
        return Atlas(
            model=FunctionModel(parent),
            mode="suggest",
            verifier=allow,
            authorize=allow,
            storage=storage,
            members={"checker": Member(child, "Check the table.")},
        )

    async with SQLiteStore(tmp_path) as db, create(None if promote else db) as agent:
        await agent.submit(a, "r", "private parent input")
        waiting = await agent.tick(a)
        assert waiting.status == "waiting" and not waiting.history, (waiting.reason, ids)
        if promote:
            await agent.save_waiting(a, "r", db)
    async with SQLiteStore(tmp_path) as db, create(db) as agent:
        await agent.answer(a, "r", {"baseline": "row 83"})
        task = await agent.tick(a)
        assert task.status == "completed" and task.result == "done", (
            task.reason,
            ids,
            [m[-390:] for m in steps],
        )
        assert "Which baseline?" in steps[2] and "row 83" in steps[2], steps[2][-1250:]
        assert len(ids[1]) == 1 and all(x == ids[1] for x in ids[2:])
        assert len(seen) == 2 and "check the table" in seen[1][1] and "row 83" in seen[1][1]
        assert "private parent input" not in seen[1][1]
        assert [(item["task"], item["summary"]) for item in task.history] == [
            ("check the table", "matched baseline")
        ]
        await agent.remove(a, "r")
        assert not list(tmp_path.glob("*.delegates"))


def _shirt_models(task_ids, seen):
    async def member(messages, info):
        task_id = DelegationTasks.child_id()
        task_ids.add(task_id)
        seen.append(str(messages))
        if len(seen) == 1:
            return call("ask_parent", question="what size?")
        if len(seen) == 2:
            return call("ask_parent", question="what color?")
        return say("large black shirt")

    replies = iter(["delegate", "size", "large", "color", "black", "done"])

    async def parent(messages, info):
        action = next(replies)
        if action == "delegate":
            return call("delegate_task", agent_name="checker", task="select shirt")
        if action in ("size", "color"):
            assert f"what {action}?" in str(messages)
            return call("ask_user", questions=[{"id": action, "question": f"choose {action}"}])
        if action == "done":
            assert "large black shirt" in str(messages)
            return say("checked")
        return call("answer_task", task_id=next(iter(task_ids)), answer=action)

    return member, parent


async def test_mds_successive_questions_keep_original_brief_and_budget(a, allow, tmp_path):
    task_ids = set()
    seen = []

    member, parent = _shirt_models(task_ids, seen)
    for key, answer in [(None, None), ("size", "large"), ("color", "black")]:
        async with (
            SQLiteStore(tmp_path) as db,
            Atlas(
                storage=db,
                model=FunctionModel(parent),
                verifier=allow,
                authorize=allow,
                members={"checker": Member(FunctionModel(member), "Check")},
            ) as agent,
        ):
            if key:
                await agent.answer(a, "job", {key: answer})
            else:
                await agent.submit(a, "job", "choose")
            item = await agent.tick(a)
            if key != "color":
                assert item.status == "waiting" and not item.history, (item, len(seen))
            else:
                assert item.status == "completed" and item.result == "checked", (item, len(seen))
                assert [x["task"] for x in item.history] == ["select shirt"]
                assert (await agent.trace(a, "job"))["harness_usage"]["tools"] == 5
    assert len(task_ids) == 1 and len(seen) == 3
    assert all(t in seen[-1] for t in ("select shirt", "large", "black"))


@pytest.mark.parametrize("action", ["cancel", "revoke"])
async def test_mds_restored_question_checks_access_and_cancellation(a, allow, tmp_path, action):
    member, seen = scripted(call("ask_parent", question="Need input"))
    steps = []

    async def parent(messages, info):
        steps.append(str(messages))
        if len(steps) == 1:
            return call("delegate_task", agent_name="checker", task="check")
        if len(steps) == 2:
            return call("ask_user", questions=[{"id": "input", "question": "Which value?"}])
        if len(steps) == 3:
            return call("cancel_task", task_id=next(iter(DelegationTasks.current().records)))
        return say("stopped")

    grant = True

    def authorize(access, op, details):
        return grant or op != "delegate"

    async with (
        SQLiteStore(tmp_path) as db,
        Atlas(
            storage=db,
            model=FunctionModel(parent),
            verifier=allow,
            authorize=authorize,
            members={"checker": Member(member, "Check")},
        ) as agent,
    ):
        await agent.submit(a, "job", "check it")
        assert (await agent.tick(a)).status == "waiting"
        await agent.answer(a, "job", {"input": "some value"})
        grant = action != "revoke"
        result = await agent.tick(a)
        if action == "revoke":
            assert result.status == "blocked" and len(steps) == 2
        else:
            assert result.status == "completed" and result.result == "stopped"
        assert not result.history and len(seen) == 1


async def test_delegated_grant_cannot_acquire_tools(a, allow):
    model, seen = scripted(say())
    async with Atlas(
        model=model,
        mode="suggest",
        members={"checker": Member(model, "Check")},
        tools={"external": allow},
        authorize=allow,
        verifier=allow,
        clock=lambda: 10.0,
    ) as agent:
        await agent.submit(a, "r", "private", deadline=100, delegated=True)
        assert (await agent.tick(a)).result == "42"
        assert not {"read_data", "delegate_task"} & seen[0][0]


async def test_native_output_budget(a, allow):
    model, seen = scripted(say("not verified"), say("retry"))
    async with Atlas(model=model, verifier=lambda _: False, request_limit=1, authorize=allow) as agent:
        await agent.submit(a, "r", "task")
        result = await agent.tick(a)
        assert result.status == "blocked" and not result.result
        assert len(seen) == 1


async def test_harness_learning_and_native_review(a, allow):
    model, seen = scripted(say())
    verifier, judgments = structured(*[dict(passed=True) for _ in range(4)])
    learner, _ = structured(dict(signals=[dict(quote="short", topic="style", value="brief")]))
    rule = dict(id="count", source="host", version="1", range="all")
    async with HyperBot.from_models(
        model=model,
        review_model=verifier,
        learning_model=learner,
        readers={
            "count": lambda _: dict(
                source="host",
                version="1",
                range="all",
                status="verified",
                complete=True,
                ref="r",
                summary="42",
            )
        },
        authorize=allow,
    ) as bot:
        await bot.learning.configure(a, auto=True)
        await bot.learning.remember(a, dict(topic="language", value="Chinese"))
        result = await bot.run(access=a, request_id="r", objective="short", evidence=[rule])
        assert result.delivery == "ready" and result.candidate == "42", result
        assert [p["phase"] for p in judgments[1:]] == ["initial", "delta", "final"]
        assert "Chinese" in seen[0][1] and "Chinese" not in str(judgments[1:])
        assert result.usage["requests"] == 1
        assert result.usage["model_roles"]["main"]["attempts"] == 1
        assert result.usage["model_totals"]["attempts"] == 1
        await bot.learning.finish(a, result.task_id, result.candidate)
        await bot.learning.collect(a)
        state = await bot.learning.personal(a)
        assert state["turns"][result.task_id]["signals"][0]["quote"] == "short"


async def test_host_harness_capabilities(a, allow):
    model, seen = scripted(say(), say("43"))
    rule = dict(id="count", source="host", version="1", range="all")

    def read(_):
        return dict(
            source="host", version="1", range="all", status="verified", complete=True, ref="r", summary="42"
        )

    def reviewer(packet):
        return {"passed": packet["phase"] != "final" or packet["candidate"]["text"] == "42"}

    async with (
        ContinuousLearning(authorize=allow) as learning,
        ResearchSupervisor(authorize=allow, readers={"count": read}, reviewer=reviewer) as supervisor,
    ):
        await learning.remember(a, dict(topic="language", value="Chinese"))
        agent = Agent(model)
        session = await supervisor.open(a, dict(id="r", text="count", requires=["count"]), [rule])
        caps = await learning.capabilities(a, "count", "r")
        result = await agent.run("count", capabilities=[*caps, session.output_guardrail()])
        assert result.output == "42" and "Chinese" in seen[0][1]
        assert not {"write_memory", "delete_memory"} & seen[0][0]
        with pytest.raises(OutputBlocked):
            await agent.run("count", capabilities=[session.output_guardrail()])
        assert (await session.progress())["repairs"] == 1
        await learning.forget(a, "language")
        with pytest.raises(Denied):
            await agent.run("count", capabilities=caps)
        assert len(seen) == 2


async def test_invalid_native_review_fails_closed(a, allow):
    model, _ = scripted(say("not a judgment"))
    async with ResearchSupervisor(model=model, authorize=allow) as supervisor:
        session = await supervisor.open(a, dict(id="r", text="verify"))
        result = await session.check("answer")
        assert not result.allowed and result.code == "REVIEW_UNAVAILABLE"


async def test_hosted_waiting_checkpoint_prevents_repeated_writes(a, allow, tmp_path):
    model, seen = scripted(call("ask_user", questions=[dict(id="q", question="Continue?")]))
    dispatched = []

    async def host(turn):
        await turn.reserve_effect("write", {"key": "same"})
        dispatched.append(turn.task.id)
        await turn.run_agent(model, "start", instructions="test", deps=None)

    async with (
        SQLiteStore(tmp_path) as db,
        Atlas(harness=host, verifier=allow, authorize=allow) as agent,
    ):
        await agent.submit(a, "task", "draft")
        assert (await agent.tick(a)).status == "waiting"
        await agent.save_waiting(a, "task", db)
    async with SQLiteStore(tmp_path) as db:
        agent = Atlas(harness=host, verifier=allow, authorize=allow, storage=db)
        await agent.answer(a, "task", {"q": "yes"})
        result = await agent.tick(a)
        assert result.status == "blocked" and result.reason == "Denied"
        assert dispatched == ["task"] and len(seen) == 1
