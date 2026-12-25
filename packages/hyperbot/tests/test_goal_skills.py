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


async def create(agent, a, title, criterion="confirm totals"):
    goal = await agent.goals.draft(
        a, title, GoalPlan(milestones=[Milestone(name="one", criterion=criterion)])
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
                Candidate(
                    step=1,
                    objective="sum target",
                    kind="offline",
                    reason="apply",
                    skill_id=skill,
                )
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


async def dispatch_team(agent, a, title, skill=None, *, limit=8, dual=True):
    key = await create(agent, a, title, "双人 confirm totals" if dual else "confirm totals")
    spec = PortfolioPolicy(
        allocations=[Allocation(goal_id=key, daily_tasks=1, cooperate=True)],
        days=1,
        daily_tasks=6,
        requests_per_task=limit,
        daily_requests=32,
    )
    binding, _ = await agent.portfolio.preview(a, spec)
    await agent.portfolio.configure(a, spec, expected=binding)
    await agent.goals.review(a, key, lambda *_: replan(skill))
    return key, await agent.portfolio.dispatch(a)


async def test_organization_distill_reuse_and_withdraw(a, allow):
    from hyperbot.atlas.cooperation import Finding, Verdict
    from hyperbot.goal_team import GoalTeam, Organization

    calls = []
    plan = Organization(lead="证据核查", specialist="数据核算", review="独立重算")

    async def respond(packet, schema):
        calls.append(schema)
        if schema is Organization:
            return plan
        if schema is Finding:
            assert "draft" not in packet["topic"] and not packet["evidence"]
            return Finding(evidence="source evidence", followup="")
        assert packet["topic"]["draft"] == "private values" and len(packet["evidence"]) == 2
        return Verdict(approved=True, report="secret output")

    async def execute(turn):
        await turn.charge("requests", turn.host.request_limit)
        return await GoalTeam(turn).run("private values", respond)

    async with Atlas(authorize=allow, harness=execute, verifier=allow) as agent:
        source, t = await dispatch_team(agent, a, "reconcile first")
        assert (await agent.tick(a, t.id)).status == "completed"
        assert calls == [Organization, Finding, Finding, Verdict]
        book = agent.goal_skills
        with pytest.raises(Conflict):
            await propose(book, a, [t.id])
        await agent.goals.accept(a, source, 1, t.id)
        draft = await propose(book, a, [t.id])
        assert draft["organization"] == plan.model_dump()
        assert "source evidence" not in canonical(draft)
        key = draft["id"]
        token, _ = await book.preview(a, key)
        await book.decide(a, key, activate=True, expected=token)
        calls.clear()
        target, t2 = await dispatch_team(agent, a, "reconcile second", key, limit=4)
        assert (await agent.tick(a, t2.id)).status == "completed"
        assert calls == [Finding, Finding, Verdict]
        state = await agent.storage.task_state(a.owner)
        assert state["tasks"][t2.id]["team_audit"]["reused"]
        assert state["tasks"][t2.id]["harness_usage"]["requests"] == 4
        assert "goal_team" not in state["tasks"][t2.id]
        assert (await agent.portfolio.view(a))["usage"]["requests"] == 9
        await agent.goals.feedback(a, source, t.id, GoalFeedback(rating="unhelpful"))
        assert not (await agent.goals.view(a, target))[0].skills


@pytest.mark.parametrize("mode", ["bypass", "budget", "change"])
async def test_team_cannot_skip_or_replace_verdict(a, allow, mode):
    from hyperbot.atlas.cooperation import Finding, Verdict
    from hyperbot.goal_team import GoalTeam, Organization

    async def respond(packet, schema):
        if schema is Organization:
            return Organization(lead="风险分析", specialist="成果编排", review="逐项验收")
        if schema is Finding:
            return Finding(evidence="x", followup="extra" if mode == "budget" else "")
        return Verdict(approved=True, report="approved")

    async def execute(turn):
        await turn.charge("requests", turn.host.request_limit)
        if mode != "bypass":
            await GoalTeam(turn).run("draft", respond)
        return "altered"

    async with Atlas(authorize=allow, harness=execute, verifier=allow) as agent:
        _, t = await dispatch_team(agent, a, "demo", limit=5)
        assert (await agent.tick(a, t.id)).status == "blocked"
        state = await agent.storage.task_state(a.owner)
        assert "goal_verified" not in state["tasks"][t.id]
        if mode == "budget":
            assert state["tasks"][t.id]["harness_usage"]["requests"] == 5


def test_team_rejects_write_scope_and_unfunded_policy():
    from hyperbot.goal_events import GoalResources

    for resources, limit in [
        (GoalResources(write_files=["report.txt"]), 12),
        (GoalResources(post_apps=["send"]), 12),
        (None, 2),
    ]:
        with pytest.raises(ValueError):
            PortfolioPolicy(
                allocations=[Allocation(goal_id="goal", daily_tasks=1, cooperate=True, resources=resources)],
                days=1,
                daily_tasks=1,
                requests_per_task=limit,
            )


async def test_team_recovers_after_parent_retry_without_repeating_reads(a, allow, now):
    from hyperbot.atlas.cooperation import Finding, Verdict
    from hyperbot.goal_team import GoalTeam, Organization

    reads = []
    calls = []

    async def respond(packet, schema):
        calls.append(schema)
        if schema is Organization:
            return Organization(lead="风险分析", specialist="成果编排", review="逐项验收")
        if schema is Finding:
            return Finding(evidence="validated", followup="")
        if calls.count(Verdict) == 1:
            raise ConnectionError
        return Verdict(approved=True, report="complete")

    async def execute(turn):
        draft = None
        if not turn.row.get("goal_team"):
            reads.append(turn.task.id)
            draft = "initial"
        return await GoalTeam(turn).run(draft, respond)

    async with Atlas(authorize=allow, clock=lambda: now[0], harness=execute, verifier=allow) as agent:
        _, task = await dispatch_team(agent, a, "reconcile")
        assert (await agent.tick(a, task.id)).status == "queued"
        now[0] += 6
        assert (await agent.tick(a, task.id)).status == "completed"
        assert reads == [task.id]
        assert calls == [Organization, Finding, Finding, Verdict, Verdict]
        audit = (await agent.portfolio.view(a))["recent"][0]["team_audit"]
        assert audit["requests"] == 5


async def test_team_withdrawal_during_review_fences_all_members(a, allow):
    from hyperbot.atlas.cooperation import Finding, Verdict
    from hyperbot.goal_team import GoalTeam, Organization

    async def execute(turn):
        async def respond(packet, schema):
            if schema is Organization:
                return Organization(lead="证据核查", specialist="数据核算", review="独立重算")
            if schema is Finding:
                return Finding(evidence="checked", followup="")
            binding, _ = await agent.portfolio.preview(a, None)
            await agent.portfolio.configure(a, None, expected=binding)
            return Verdict(approved=True, report="stale")

        return await GoalTeam(turn).run("draft", respond)

    async with Atlas(authorize=allow, harness=execute, verifier=allow) as agent:
        _, task = await dispatch_team(agent, a, "reconcile")
        with pytest.raises(Stale):
            await agent.tick(a, task.id)
        row = (await agent.storage.task_state(a.owner))["tasks"][task.id]
        assert row["task"]["status"] == "cancelled"
        assert not {"goal_team", "organization", "goal_verified"}.intersection(row)


async def test_small_team_exact_budget_and_size_mismatch(a, allow):
    from hyperbot.atlas.cooperation import Finding, Verdict
    from hyperbot.goal_team import GoalTeam, SmallOrganization

    calls = []

    async def respond(packet, schema):
        calls.append(schema)
        if schema is SmallOrganization:
            return SmallOrganization(lead="证据核查", review="逐项验收")
        if schema is Finding:
            return Finding(evidence="checked", followup="")
        return Verdict(approved=True, report="secret output")

    async def execute(turn):
        assert turn.remaining_limits().request_limit == 1
        await turn.charge("requests", turn.host.request_limit)
        return await GoalTeam(turn).run("private values", respond)

    async with Atlas(authorize=allow, harness=execute, verifier=allow) as agent:
        source, task = await dispatch_team(agent, a, "reconcile small", limit=4, dual=False)
        assert (await agent.tick(a, task.id)).status == "completed"
        assert calls == [SmallOrganization, Finding, Verdict]
        await agent.goals.accept(a, source, 1, task.id)
        book = agent.goal_skills
        draft = await propose(book, a, [task.id])
        assert "specialist" not in draft["organization"]
        key = draft["id"]
        token, _ = await book.preview(a, key)
        await book.decide(a, key, activate=True, expected=token)
        calls.clear()
        _, target = await dispatch_team(agent, a, "reconcile next", key, limit=3, dual=False)
        assert (await agent.tick(a, target.id)).status == "completed"
        assert calls == [Finding, Verdict]
        _, held = await dispatch_team(agent, a, "reconcile complex", key, limit=4)
        assert held is None
        report = await agent.portfolio.view(a)
        item = next(r for r in report["goals"] if r["title"] == "reconcile complex")
        assert item["minimum_requests"] == 5 and not item["reuse_team"]


async def test_handoff_learns_method_without_crediting_absent_specialist(a, allow):
    from hyperbot.atlas.cooperation import Finding, Verdict
    from hyperbot.goal_team import GoalTeam, Organization

    async def respond(packet, schema):
        if schema is Organization:
            return Organization(lead="证据核查", specialist="数据核算", review="独立重算")
        if schema is Finding:
            if packet["name"] == "数据核算":
                raise TimeoutError
            return Finding(evidence="checked", followup="")
        return Verdict(approved=True, report="secret output")

    async def execute(turn):
        return await GoalTeam(turn).run("private values", respond)

    async with Atlas(authorize=allow, harness=execute, verifier=allow) as agent:
        source, task = await dispatch_team(agent, a, "reconcile handoff")
        assert (await agent.tick(a, task.id)).status == "completed"
        audit = (await agent.portfolio.view(a))["recent"][0]["team_audit"]
        assert audit["assignments"] == ["证据核查", "证据核查", "复核"]
        assert not audit["as_planned"]
        await agent.goals.accept(a, source, 1, task.id)
        draft = await propose(agent.goal_skills, a, [task.id])
        assert "organization" not in draft


async def test_mutual_checks_are_budgeted_blind_and_distinct(a, allow):
    from hyperbot.atlas.cooperation import Finding, Verdict
    from hyperbot.goal_team import GoalTeam, Organization

    checks = []
    attempts = []

    async def respond(packet, schema):
        if schema is Organization:
            return Organization(lead="证据核查", specialist="数据核算", review="独立重算")
        if schema is Verdict:
            assert len(packet["evidence"]) == 4
            return Verdict(approved=True, report="approved")
        name = packet["name"]
        if packet["task"].startswith("对照原始材料"):
            assert {e["author"] for e in packet["evidence"]} == {"证据核查", "数据核算"}
            checks.append(name)
            return Finding(evidence="cross-checked", followup="")
        assert "draft" not in packet["topic"] and not packet["evidence"] and not packet["board"]
        attempts.append(name)
        if name == "数据核算" and attempts.count(name) == 1:
            raise TimeoutError
        return Finding(evidence="calculation", followup="")

    async def execute(turn):
        assert turn.remaining_limits().request_limit == 2
        await turn.charge("requests", turn.host.request_limit)
        return await GoalTeam(turn).run("draft", respond)

    async with Atlas(authorize=allow, harness=execute, verifier=allow) as agent:
        key = await create(agent, a, "check", "交叉核验")
        spec = PortfolioPolicy(
            allocations=[Allocation(goal_id=key, daily_tasks=1, cooperate=True)],
            daily_tasks=1,
            days=1,
            requests_per_task=8,
        )
        binding, _ = await agent.portfolio.preview(a, spec)
        await agent.portfolio.configure(a, spec, expected=binding)
        await agent.goals.review(a, key, lambda *_: replan(None))
        assert (await agent.portfolio.view(a))["goals"][0]["minimum_requests"] == 7
        task = await agent.portfolio.dispatch(a)
        assert (await agent.tick(a, task.id)).status == "completed"
        assert attempts.count("数据核算") == 2
        assert sorted(checks) == sorted(["证据核查", "数据核算"])
