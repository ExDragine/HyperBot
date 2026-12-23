from unittest.mock import patch

import pytest
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai_harness.planning import PlanItem

from hyperbot import Atlas, Conflict, Denied, SQLiteStore, Stale, goal_skills
from hyperbot.core import canonical
from hyperbot.goal_events import Adjustment, Candidate
from hyperbot.goal_learning import GoalFeedback
from hyperbot.goal_skills import SkillCheck, execution_method
from hyperbot.goals import GoalPlan, GoalReplan, GoalReview, Milestone, review_current
from hyperbot.learning.skills import Method
from hyperbot.portfolio import Allocation, PortfolioPolicy

METHOD = Method(
    goal="Reconcile totals",
    triggers=["reconcile"],
    exclude=["skip"],
    inputs="line items",
    steps=["group by date", "sum and check"],
    stop="missing date",
    acceptance="totals agree",
)
CHECK = SkillCheck(
    passed=True, positive="reconcile invoices", unrelated="plan a picnic", excluded="skip reconcile"
)


async def create(agent, a, title):
    goal = await agent.goals.draft(
        a, title, GoalPlan(milestones=[Milestone(name="one", criterion="confirm totals")])
    )
    return (await agent.goals.manage(a, goal.id, "confirm")).id


async def example(agent, a, title):
    source = await create(agent, a, title)
    _, offer = await agent.goals.review(
        a, source, lambda *_: GoalReview(assessment="check", action="source only private values")
    )
    task = await agent.goals.execute(a, source, offer.id)
    assert (await agent.tick(a, task.id)).status == "completed"
    return source, task.id


async def propose(book, a, ids, method=METHOD, check=CHECK):
    def compose(packet):
        assert "private values" not in canonical(packet) and "secret output" not in canonical(packet)
        return method

    return await book.propose(a, ids, compose=compose, verify=lambda _: check)


async def answer(messages, info):
    return ModelResponse(parts=[TextPart("secret output")])


def replan(skill):
    return GoalReplan(
        assessment="current",
        adjustment=Adjustment(
            relevant=True,
            reason="transfer",
            steps=[PlanItem(content="verify")],
            candidates=[
                Candidate(step=1, objective="sum target", kind="offline", reason="apply", skill_id=skill)
            ],
        ),
    )


async def test_verified_sources_independent_evals_recall_and_revocation(a, allow, tmp_path):
    async with (
        SQLiteStore(tmp_path) as store,
        Atlas(storage=store, authorize=allow, model=FunctionModel(answer), verifier=allow) as agent,
    ):
        book = agent.goal_skills
        source, task = await example(agent, a, "reconcile first")
        with pytest.raises(Conflict):
            await propose(book, a, [task])
        await agent.goals.accept(a, source, 1, task)
        second, other = await example(agent, a, "reconcile second")
        await agent.goals.feedback(a, second, other, GoalFeedback(rating="helpful"))
        groups = (await book.catalog(a))["patterns"]
        assert len(groups) == 1 and len(groups[0]["sources"]) == 2
        assert not (await book.catalog(a.model_copy(update={"scope_id": "other"})))["patterns"]
        with pytest.raises(Conflict):
            await propose(book, a, [task, task])
        for check in (
            CHECK.model_copy(update={"passed": False}),
            CHECK.model_copy(update={"unrelated": "reconcile false positive"}),
        ):
            with pytest.raises(Denied):
                await propose(book, a, [task], check=check)
        with pytest.raises(Denied):
            await propose(
                book, a, [task], method=METHOD.model_copy(update={"inputs": "https://private.invalid"})
            )
        assert not (await book.catalog(a))["skills"]
        draft = await propose(book, a, [task, other])
        key = draft["id"]
        assert draft["passed"] == 3
        target = await create(agent, a, "reconcile new")
        negative = await create(agent, a, "skip reconcile")
        assert not (await agent.goals.view(a, target))[0].skills
        token, info = await book.preview(a, key)
        assert not info["active"]
        with pytest.raises(Stale):
            await book.decide(a, key, activate=True, expected="changed")
        await book.decide(a, key, activate=True, expected=token)
        with pytest.raises(Stale):
            await book.decide(a, key, activate=False, expected=token)
        assert not (await agent.goals.view(a, negative))[0].skills
        assert not (await agent.goals.view(a, second))[0].skills

    async with SQLiteStore(tmp_path) as store, Atlas(storage=store, authorize=allow) as agent:
        goal, _ = await agent.goals.view(a, target)
        assert goal.skills[key] == draft
        for secret in (task, source, other, "private values", "secret output"):
            assert secret not in canonical(goal.skills)
        spec = PortfolioPolicy(allocations=[Allocation(goal_id=target, daily_tasks=1)], days=1, daily_tasks=1)
        binding, _ = await agent.portfolio.preview(a, spec)
        await agent.portfolio.configure(a, spec, expected=binding)
        with pytest.raises(Conflict):
            await agent.goals.review(a, target, lambda *_: replan("0" * 16))
        await agent.goals.review(a, target, lambda *_: replan(key))
        queued = await agent.portfolio.dispatch(a)
        assert not queued.run.scopes
        await agent.goals.feedback(a, second, other, GoalFeedback(rating="unhelpful"))
        assert not (await agent.goal_skills.catalog(a))["skills"]
        assert (await agent.tick(a, queued.id)).status == "cancelled"
        assert not (await agent.goals.view(a, target))[0].skills
        await agent.goals.feedback(a, second, other, GoalFeedback(rating="helpful"))
        assert not (await agent.goal_skills.catalog(a))["skills"]


async def test_goal_skill_withdrawal_during_distillation_and_deleted_evidence(a, allow):
    async with Atlas(authorize=allow, model=FunctionModel(answer), verifier=allow) as agent:
        source, task = await example(agent, a, "one")
        await agent.goals.feedback(a, source, task, GoalFeedback(rating="helpful"))
        book = agent.goal_skills

        async def changed(packet):
            await agent.goals.adapt(a, source, False)
            return CHECK

        with pytest.raises(Stale):
            await book.propose(a, [task], compose=lambda _: METHOD, verify=changed)
        assert not (await book.catalog(a))["skills"]
        await agent.goals.adapt(a, source, True)
        draft = await propose(book, a, [task])
        binding, _ = await book.preview(a, draft["id"])
        await agent.remove(a, task)
        with pytest.raises(Stale):
            await book.decide(a, draft["id"], activate=True, expected=binding)
        assert not (await book.catalog(a))["patterns"]


async def test_offline_transfer_checks_method_and_never_trains_on_itself(a, allow):
    executions, checks = [], []

    async def harness(turn):
        method = await execution_method(turn)
        executions.append(method)
        result = await turn.run_agent(
            FunctionModel(answer), canonical({"method": method}), instructions="check", deps=None
        )
        return result.output

    async def verifier(packet):
        checks.append(packet.get("acceptance"))
        return True

    async with Atlas(authorize=allow, harness=harness, verifier=verifier) as agent:
        source, task = await example(agent, a, "first")
        await agent.goals.accept(a, source, 1, task)
        book = agent.goal_skills
        draft = await propose(book, a, [task])
        key = draft["id"]
        binding, _ = await book.preview(a, key)
        await book.decide(a, key, activate=True, expected=binding)
        target = await create(agent, a, "reconcile another")
        spec = PortfolioPolicy(allocations=[Allocation(goal_id=target, daily_tasks=1)], days=1, daily_tasks=1)
        binding, _ = await agent.portfolio.preview(a, spec)
        await agent.portfolio.configure(a, spec, expected=binding)
        wrong = replan(key)
        wrong.adjustment.candidates[0] = wrong.adjustment.candidates[0].model_copy(
            update={"strategy": "draft"}
        )
        with pytest.raises(Conflict):
            await agent.goals.review(a, target, lambda *_: wrong)
        await agent.goals.review(a, target, lambda *_: replan(key))
        queued = await agent.portfolio.dispatch(a)
        assert (await agent.tick(a, queued.id)).status == "completed"
        assert executions == [None, draft]
        assert checks[-1] == {"method": METHOD.model_dump(), "tools": []}
        await agent.goals.accept(a, target, 1, queued.id)
        assert (await book.catalog(a))["skills"][0]["transfers"]["endorsed"] == 1
        with pytest.raises(Conflict):
            await propose(book, a, [queued.id])


async def test_withdrawal_retires_cached_plan_and_pending_notice(a, allow, now):
    async with Atlas(
        authorize=allow, clock=lambda: now[0], model=FunctionModel(answer), verifier=allow
    ) as agent:
        source, task = await example(agent, a, "first")
        await agent.goals.accept(a, source, 1, task)
        book = agent.goal_skills
        key = (await propose(book, a, [task]))["id"]
        binding, _ = await book.preview(a, key)
        await book.decide(a, key, activate=True, expected=binding)
        target = await create(agent, a, "reconcile tomorrow")
        spec = PortfolioPolicy(allocations=[Allocation(goal_id=target, daily_tasks=1)], days=1, daily_tasks=1)
        binding, _ = await agent.portfolio.preview(a, spec)
        await agent.portfolio.configure(a, spec, expected=binding)
        now[0] += 31
        assert await agent.goals.tick(a, lambda *_: replan(key), lambda *_: "check the plan")
        msg = next(m for m in await agent.messages(a) if m["task"] == target)
        assert review_current(await agent.storage.task_state(a.owner), msg)
        binding, _ = await book.preview(a, key)
        await book.decide(a, key, activate=False, expected=binding)
        assert not review_current(await agent.storage.task_state(a.owner), msg)
        goal, tasks = await agent.goals.view(a, target)
        assert goal.reports and not goal.latest(tasks)
        assert not await agent.portfolio.dispatch(a)
        await agent.portfolio.maintain(a)
        assert (await agent.goals.view(a, target))[0].events


@pytest.mark.parametrize("count", [1, 8, 32])
async def test_dispatch_checks_only_the_selected_skill_before_and_after_authorization(a, allow, count):
    async with Atlas(authorize=allow, model=FunctionModel(answer), verifier=allow) as agent:
        source, task = await example(agent, a, "source")
        await agent.goals.accept(a, source, 1, task)
        book = agent.goal_skills
        for index in range(count):
            method = METHOD.model_copy(update={"goal": f"method {index}"})
            key = (await propose(book, a, [task], method=method))["id"]
            token, _ = await book.preview(a, key)
            await book.decide(a, key, activate=True, expected=token)

        target = await create(agent, a, "reconcile new")
        spec = PortfolioPolicy(allocations=[Allocation(goal_id=target, daily_tasks=1)], days=1, daily_tasks=1)
        binding, _ = await agent.portfolio.preview(a, spec)
        await agent.portfolio.configure(a, spec, expected=binding)

        def choose(goal, _tasks):
            assert len(goal.skills) == count
            return replan(key)

        await agent.goals.review(a, target, choose)
        with patch.object(goal_skills, "_live", wraps=goal_skills._live) as verify:
            assert await agent.portfolio.dispatch(a)
        assert [call.args[2]["id"] for call in verify.call_args_list] == [key, key]
