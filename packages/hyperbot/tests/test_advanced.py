"""Exercise the actual Harness hooks, Monty worker and Evals using deterministic models."""

import pytest
from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai_harness.step_persistence import SqliteStepStore

from hyperbot import AdvancedHarness, Atlas, Denied, SessionKey, SkillLab, SQLiteStore
from hyperbot.atlas.advanced import step_file

pytest.importorskip("pydantic_monty")
pytest.importorskip("stackone_defender")


def call(name, **args):
    return ModelResponse(parts=[ToolCallPart(name, args)])


def say(value):
    return ModelResponse(parts=[TextPart(value)])


async def test_workflow_code_peers_and_dynamic_routing(a, allow):
    requests = []
    responses = iter(
        [
            call("run_code", code="6*7"),
            call("send_message", to="analyze", text="peer-note"),
            call("run_workflow", code="await analyze(task='compare')"),
            call("advisor", prompt="give advice"),
            say("done"),
        ]
    )

    async def main(messages, info):
        requests.append(str(messages))
        return next(responses, say("done"))

    selected = []

    async def expert(messages, info):
        selected.append(str(messages))
        return say("expert opinion")

    async def choose(messages, info):
        return call(info.output_tools[0].name, choice="expert")

    async def basic(messages, info):
        return say("basic opinion")

    profile = AdvancedHarness(
        basic=FunctionModel(basic), expert=FunctionModel(expert), decision=FunctionModel(choose)
    )

    async def host(turn):
        return (await turn.run_agent(FunctionModel(main), "demo", instructions="test", deps=None)).output

    async with Atlas(advanced=profile, authorize=allow, verifier=allow, harness=host) as agent:
        await agent.submit(a, "demo", "test")
        task = await agent.tick(a)
        assert task.result == "done", task
        assert "content=42" in requests[1] and "Budget remaining" in requests[1]
        assert len(selected) == 2 and "peer-note" in selected[0], selected
        assert "expert opinion" in requests[3]
        assert "peer-note" not in selected[-1]
        assert "expert opinion" in requests[-1] and "background" in requests[-1].lower()


async def test_advanced_checkpoint_log_and_cleanup(a, allow, tmp_path):
    responses = iter(
        [call("fetch"), call("ask_user", questions=[{"id": "q", "question": "Continue?"}]), say("ok")]
    )
    seen = []

    async def fetch() -> str:
        return "X" * 20000

    async def answer(messages, info):
        seen.append(str(messages))
        return next(responses)

    async def host(turn):
        history = SessionKey.personal(a).project(
            [
                ModelRequest(parts=[UserPromptPart("prior_question")]),
                say("prior_answer"),
                ModelRequest(parts=[UserPromptPart("prior_unanswered")]),
            ]
            if not turn.task.answers
            else []
        )
        result = await turn.run_agent(
            FunctionModel(answer),
            "demo",
            instructions="test",
            deps=None,
            tools=[fetch],
            conversation=history,
        )
        if turn.task.answers:
            assert not history.messages and not history.deferred_tool_requests
        return result.output if result else None

    async with SQLiteStore(tmp_path) as db:
        agent = Atlas(
            storage=db,
            request_limit=3,
            advanced=AdvancedHarness(),
            authorize=allow,
            verifier=allow,
            harness=host,
        )
        await agent.submit(a, "durable", "test")
        waiting = await agent.tick(a)
        assert waiting.status == "waiting", waiting
        state = await db.apply("tasks", a.owner)
        assert any("X" * 20000 in entry["content"] for entry in state["tasks"]["durable"]["work_log"])
        assert "X" * 20000 not in seen[1]
        file = step_file(db, a.owner, "durable")
        assert file.is_file()
        assert "prior_answer" in seen[0] and "prior_unanswered" in seen[0]
        steps = SqliteStepStore(database=file)
        snapshot = await steps.latest_snapshot(run_id=state["tasks"]["durable"]["step_run"])
        assert snapshot and "prior_" not in str(snapshot.messages) and "fetch" in str(snapshot.messages)
    async with SQLiteStore(tmp_path) as db:
        agent = Atlas(
            storage=db,
            request_limit=3,
            advanced=AdvancedHarness(),
            authorize=allow,
            verifier=allow,
            harness=host,
        )
        await agent.answer(a, "durable", {"q": "yes"})
        result = await agent.tick(a)
        assert result.result == "ok", result
        assert "1 request including this one" in seen[-1]
        assert "prior_" not in seen[-1]
        trace = await agent.trace(a, "durable")
        assert (
            trace["recovery"]["last_settled_step"] is not None and trace["recovery"]["work_log_entries"] > 0
        )
        await agent.remove(a, "durable")
        assert not file.exists()


async def test_permissions_and_uncertain_judge_prevent_effect(a, allow):
    writes = []
    seen = []

    async def send_private_message() -> str:
        writes.append("sent")
        return "sent"

    async def shell() -> str:
        writes.append("shell")
        return "shell"

    async def judge(messages, info):
        seen.append(str(messages))
        return call(info.output_tools[0].name, answer="unsure")

    responses = iter([call("shell"), call("send_private_message"), say("declined")])

    async def answer(messages, info):
        return next(responses)

    async def host(turn):
        result = await turn.run_agent(
            FunctionModel(answer), "demo", instructions="test", deps=None, tools=[shell, send_private_message]
        )
        return result.output

    profile = AdvancedHarness(decision=FunctionModel(judge), judged_tools=("send_private_message",))
    async with Atlas(advanced=profile, authorize=allow, verifier=allow, harness=host) as agent:
        await agent.submit(a, "send", "test")
        task = await agent.tick(a)
        assert not writes and seen and task.result == "declined", task


def draft(goal):
    return {
        "method": {
            "goal": goal,
            "triggers": ["capitalize"],
            "exclude": ["ignore"],
            "steps": ["upper"],
            "inputs": "text",
            "stop": "invalid",
            "acceptance": "uppercase",
        },
        "code": "def solve(text): return text.upper()",
    }


def samples(goal):
    return {
        "cases": [
            {"text": "ab", "expected": "AB", "kind": "normal"},
            {"text": "z", "expected": "Z", "kind": "boundary"},
            {"text": " ", "expected": " ", "kind": "invalid"},
        ]
    }


async def test_lab_real_evals_owner_consent_and_revocation(a, allow):
    async with SkillLab(authorize=allow) as lab:
        with pytest.raises(Denied):
            await lab.propose(a, "uppercase", compose=draft, challenge=samples, verify=allow, automatic=True)
        await lab.configure(a, True)
        item = await lab.propose(
            a, "uppercase", compose=draft, challenge=samples, verify=allow, automatic=True
        )
        key = item["id"]
        assert item["passed"] == 3 and not await lab.recall(a, "capitalize")
        with pytest.raises(Denied):
            await lab.run(a, key, "test")
        await lab.decide(a, key, True)
        assert await lab.recall(a, "capitalize")
        assert await lab.run(a, key, "aBc") == "ABC"
        await lab.decide(a, key, False)
        with pytest.raises(Denied):
            await lab.run(a, key, "test")


@pytest.mark.parametrize(
    "code", ["def solve(text): return 'bad'", "def solve(text):\n    import os\n    return text"]
)
async def test_lab_rejects_bad_candidates(a, allow, code):
    async with SkillLab(authorize=allow) as lab:
        with pytest.raises(Denied):
            await lab.propose(
                a,
                "uppercase",
                compose=lambda goal: {**draft(goal), "code": code},
                challenge=samples,
                verify=allow,
            )
        assert not await lab.list(a)


async def test_demonstrations_and_replacement(a, allow):
    async with SkillLab(authorize=allow) as lab:
        kwargs = dict(compose=draft, challenge=samples, verify=allow)
        item = await lab.propose(
            a, "uppercase", examples=[dict(text="aBc", expected="ABC", kind="normal")], **kwargs
        )
        assert item["passed"] == 4
        await lab.decide(a, item["id"], True)
        with pytest.raises(Denied):
            await lab.propose(
                a, "bad", examples=[dict(text="abc", expected="wrong", kind="normal")], **kwargs
            )
        updated = await lab.propose(a, "new", replace=item["id"], **kwargs)
        assert updated["passed"] == 7
        assert await lab.run(a, item["id"], "test") == "TEST"
        await lab.decide(a, updated["id"], True)
        with pytest.raises(Denied):
            await lab.run(a, item["id"], "x")
        assert await lab.run(a, updated["id"], "test") == "TEST"
