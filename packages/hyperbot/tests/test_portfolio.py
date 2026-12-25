import asyncio

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai_harness.planning import PlanItem

from hyperbot import Atlas, Conflict, Denied, SQLiteStore, Stale
from hyperbot.goal_events import Adjustment, Candidate, GoalResources
from hyperbot.goal_learning import GoalFeedback, optimize
from hyperbot.goals import GoalPlan, GoalReplan, Milestone
from hyperbot.portfolio import Allocation, PortfolioPolicy


async def goal(agent, a, title, target=None):
    plan = GoalPlan(
        milestones=[
            Milestone(name="one", criterion="verify report"),
            Milestone(name="two", criterion="publish report"),
        ]
    )
    key = (await agent.goals.draft(a, title, plan, target_date=target)).id
    await agent.goals.manage(a, key, "confirm")
    return key


def policy(*ids, total=2, requests=6, per_task=3):
    return PortfolioPolicy(
        allocations=[Allocation(goal_id=key, weight=weight, daily_tasks=limit) for key, weight, limit in ids],
        days=2,
        daily_tasks=total,
        daily_requests=requests,
        requests_per_task=per_task,
    )


async def configure(agent, a, spec):
    binding, _ = await agent.portfolio.preview(a, spec)
    return await agent.portfolio.configure(a, spec, expected=binding)


def review(text, *, kind="offline", health="on_track", impact="normal", resources=None):
    return GoalReplan(
        assessment="assessment",
        health=health,
        adjustment=Adjustment(
            relevant=True,
            reason="time to act",
            steps=[PlanItem(id="one", content="check")],
            candidates=[
                Candidate(
                    step=1, kind=kind, objective=text, reason="fill gap", impact=impact, resources=resources
                )
            ],
        ),
    )


async def propose(agent, a, key, text, **kwargs):
    await agent.goals.review(a, key, lambda *_: review(text, **kwargs))


async def test_concurrent_dispatch_that_wins_before_goal_read_occupies_the_slot(a, now):
    selected, resume = asyncio.Event(), asyncio.Event()
    delay = False

    async def authorize(access, action, details):
        nonlocal delay
        if delay and action == "goal_read" and details.get("goal_id"):
            delay = False
            selected.set()
            await resume.wait()
        return True

    async with Atlas(authorize=authorize, clock=lambda: now[0]) as agent:
        key = await goal(agent, a, "auto")
        await configure(agent, a, policy((key, 2, 2)))
        await propose(agent, a, key, "one job")
        delay = True
        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            slower = group.create_task(agent.portfolio.dispatch(a))
            await selected.wait()
            first = await agent.portfolio.dispatch(a)
            resume.set()
        assert first and slower.result() is None
        assert (await agent.portfolio.view(a))["usage"]["tasks"] == {key: 1}


async def test_portfolio_ranking_fairness_and_restart(tmp_path, a, allow, now):
    async def answer(messages, info):
        return ModelResponse(parts=[TextPart("checked")])

    def host(db):
        return Atlas(
            storage=db, authorize=allow, clock=lambda: now[0], model=FunctionModel(answer), verifier=allow
        )

    async with SQLiteStore(tmp_path) as db, host(db) as agent:
        early = await goal(agent, a, "Original")
        urgent = await goal(agent, a, "Urgent", "1970-01-02")
        advice = await goal(agent, a, "Discuss", "1970-01-01")
        assert not await agent.portfolio.dispatch(a)
        await configure(agent, a, policy((early, 5, 2), (urgent, 2, 2), (advice, 5, 0)))
        await propose(agent, a, early, "original")
        await propose(agent, a, urgent, "deadline", health="at_risk")
        view = await agent.portfolio.view(a)
        assert view["goals"][0]["goal_id"] == advice and view["goals"][0]["hold"] == "advisory"
        assert view["goals"][1]["goal_id"] == urgent
        tasks = await asyncio.gather(*(agent.portfolio.dispatch(a) for _ in range(4)))
        (task,) = [t for t in tasks if t]
        assert task.objective == "deadline" and task.run.economy and not task.run.scopes
        assert (await agent.portfolio.view(a))["hold"] == "occupied"
        assert not await agent.portfolio.dispatch(a.model_copy(update={"scope_id": "other"}))

    async with SQLiteStore(tmp_path) as db, host(db) as agent:
        assert not await agent.portfolio.dispatch(a)
        assert (await agent.tick(a, task.id)).status == "completed"
        assert (await agent.portfolio.view(a))["usage"]["requests"] == 1
        await propose(agent, a, urgent, "another urgent task", health="at_risk")
        second = await agent.portfolio.dispatch(a)
        assert second.objective == "original"
        assert (await agent.tick(a, second.id)).status == "completed"
        view = await agent.portfolio.view(a)
        assert view["usage"]["tasks"] == {early: 1, urgent: 1} and view["hold"] == "daily_tasks"
        assert not await agent.portfolio.dispatch(a)
        now[0] += 86400
        await propose(agent, a, urgent, "deadline")
        await propose(agent, a, early, "tomorrow")
        assert (await agent.portfolio.dispatch(a)).objective == "tomorrow"
        assert (await agent.portfolio.view(a))["usage"]["tasks"] == {early: 1}


async def test_portfolio_guards_owner_first_manual_preview_and_evidence_race(a, allow, now):
    async with Atlas(authorize=allow, clock=lambda: now[0]) as agent:
        key = await goal(agent, a, "A")
        await configure(agent, a, policy((key, 2, 2)))
        await propose(agent, a, key, "approve", kind="user")
        assert not await agent.portfolio.dispatch(a)
        await propose(agent, a, key, "blocked", health="blocked")
        assert not await agent.portfolio.dispatch(a)
        await propose(agent, a, key, "preview")
        g, _ = await agent.goals.view(a, key)
        await agent.goals.choose(a, key, g.revision, 1)
        assert not await agent.portfolio.dispatch(a)
        await propose(agent, a, key, "new task")
        task = await agent.portfolio.dispatch(a)
        await agent.goals.update(a, key, "new", "scope changed")
        assert (await agent.tick(a, task.id)).status == "cancelled"
        assert not (await agent.goals.view(a, key))[0].accepted
        await propose(agent, a, key, "different")
        second = await agent.portfolio.dispatch(a)
        await configure(agent, a, None)
        assert (await agent.get(a, second.id)).status == "cancelled"
        assert not (await agent.goals.view(a, key))[0].watch
        await configure(agent, a, policy((key, 2, 2)))
        assert (await agent.portfolio.view(a))["hold"] == "daily_tasks"


async def test_portfolio_activation_revocation_expiry_and_calendar_independence(a, allow, now):
    async with Atlas(authorize=allow, clock=lambda: now[0]) as agent:
        one = await goal(agent, a, "auto")
        two = await goal(agent, a, "own subscription")
        await agent.goals.watch(a, two, ["hook.ci"])
        spec = policy((one, 1, 1), (two, 5, 1))
        binding, _ = await agent.portfolio.preview(a, spec)
        await agent.goals.update(a, two, "1", "changed")
        with pytest.raises(Stale):
            await agent.portfolio.configure(a, spec, expected=binding)
        expires = await configure(agent, a, spec)
        now[0] += 31
        for i in range(2):
            assert await agent.goals.tick(a, lambda g, _: review(g.title), lambda *_: "updated")
            if not i:
                assert not await agent.portfolio.dispatch(a)
        task = await agent.portfolio.dispatch(a)
        assert task.objective == "own subscription"
        now[0] = expires
        await agent.portfolio.maintain(a)
        assert not (await agent.goals.view(a, one))[0].watch
        assert (await agent.goals.view(a, two))[0].watch.topics == ["hook.ci"]
        assert (await agent.get(a, task.id)).status == "cancelled"
        assert not await agent.portfolio.dispatch(a)


async def test_auto_harness_limits_and_revocation_during_call(a, allow, now):
    seen = []

    async def answer(messages, info):
        seen.append(1)
        return ModelResponse(parts=[ToolCallPart("read_plan", {})])

    async with Atlas(
        authorize=allow, model=FunctionModel(answer), verifier=allow, clock=lambda: now[0]
    ) as agent:
        key = await goal(agent, a, "A")
        await configure(agent, a, policy((key, 3, 2), requests=1))
        await propose(agent, a, key, "check")
        task = await agent.portfolio.dispatch(a)
        assert (await agent.tick(a, task.id)).status == "blocked"
        assert len(seen) == 1
        assert (await agent.portfolio.view(a))["hold"] == "daily_requests"
        await propose(agent, a, key, "needs help", kind="user", health="blocked")
        await agent.portfolio.maintain(a)
        assert (await agent.get(a, task.id)).status == "blocked"
        await agent.goals.update(a, key, "new", "changed scope")
        await agent.portfolio.maintain(a)
        assert (await agent.get(a, task.id)).status == "cancelled"

    async def revoke(messages, info):
        await configure(agent, a, None)
        return ModelResponse(parts=[TextPart("late output")])

    async with Atlas(
        authorize=allow, model=FunctionModel(revoke), verifier=allow, clock=lambda: now[0]
    ) as agent:
        key = await goal(agent, a, "A")
        await configure(agent, a, policy((key, 2, 1)))
        await propose(agent, a, key, "check")
        task = await agent.portfolio.dispatch(a)
        with pytest.raises(Stale):
            await agent.tick(a, task.id)
        assert (await agent.get(a, task.id)).status == "cancelled"
        assert not (await agent.get(a, task.id)).result


async def test_automatic_authority_ends_at_the_approved_milestone(a, allow, now):
    async def answer(messages, info):
        return ModelResponse(parts=[TextPart("one")])

    async with Atlas(
        authorize=allow, clock=lambda: now[0], model=FunctionModel(answer), verifier=allow
    ) as agent:
        key = await goal(agent, a, "A")
        await agent.goals.watch(a, key, ["hook.ci"])
        await configure(agent, a, policy((key, 4, 2)))
        await propose(agent, a, key, "check step one")
        task = await agent.portfolio.dispatch(a)
        await agent.tick(a, task.id)
        accepted = await agent.goals.accept(a, key, 1, task.id)
        assert accepted.current == 2 and accepted.watch.topics == ["hook.ci"]
        await propose(agent, a, key, "check step two")
        assert not await agent.portfolio.dispatch(a)
        view = await agent.portfolio.view(a)
        assert not view["authorized_milestones"] and view["goals"][0]["hold"] == "advisory"


async def test_unserved_plans_refresh_but_external_signals_cannot_dispatch(a, allow, now):
    from hyperbot import Routines
    from hyperbot.atlas.routines import Signal

    async with Atlas(authorize=allow, clock=lambda: now[0]) as agent:
        key = await goal(agent, a, "A")
        await agent.goals.watch(a, key, ["hook.ci"])
        await configure(agent, a, policy((key, 4, 1)))
        await propose(agent, a, key, "old")
        now[0] += 86400
        assert not await agent.portfolio.dispatch(a)
        assert agent.portfolio.maintenance_due(await agent.storage.task_state(a.owner), a.owner)
        await agent.portfolio.maintain(a)
        assert (await agent.goals.view(a, key))[0].events[0].source == "portfolio"
        routines = Routines(storage=agent.storage, authorize=allow, clock=agent.clock)
        await routines.publish(a, Signal(id="1", topic="hook.ci", text="build changed"))
        now[0] += 31
        await agent.goals.tick(a, lambda *_: review("suspicious"), lambda *_: "updated")
        assert not await agent.portfolio.dispatch(a)
        assert (await agent.portfolio.view(a))["goals"][0]["hold"] == "external_evidence"


async def test_recheck_global_ranking_and_denied_dispatch(a, now):
    denied = set()

    async def authorize(access, operation, details):
        if operation == "goal_dispatch" and not denied:
            await agent.goals.update(a, key, "new", "reconsider")
        return operation not in denied

    async with Atlas(authorize=authorize, clock=lambda: now[0]) as agent:
        key = await goal(agent, a, "A")
        await configure(agent, a, policy((key, 2, 1)))
        await propose(agent, a, key, "check")
        assert not await agent.portfolio.dispatch(a)
        await propose(agent, a, key, "new")
        denied.add("grant")
        with pytest.raises(Denied):
            await agent.portfolio.dispatch(a)
        assert not await agent.list(a)
        assert not (await agent.portfolio.view(a))["usage"]["tasks"]


async def test_replace_preserves_evidence_and_never_adopts_expired_preview(a, now, allow):
    async with Atlas(authorize=allow, clock=lambda: now[0]) as agent:
        key = await goal(agent, a, "A")
        spec = policy((key, 2, 1))
        await configure(agent, a, spec)
        await propose(agent, a, key, "old")
        await agent.goals.update(a, key, "1", "new requirements")
        renewed = await configure(agent, a, policy((key, 5, 1)))
        current, _ = await agent.goals.view(a, key)
        assert current.watch.managed_until == renewed
        assert [e.text for e in current.events] == ["new requirements"]
        assert not await agent.portfolio.dispatch(a)

        await propose(agent, a, key, "manual")
        current, _ = await agent.goals.view(a, key)
        offer = await agent.goals.choose(a, key, current.revision, 1)
        now[0] = offer.expires
        await configure(agent, a, spec)
        assert not await agent.portfolio.dispatch(a)
        now[0] += 901
        assert await agent.goals.tick(a, lambda *_: review("fresh"), lambda *_: "updated")
        task = await agent.portfolio.dispatch(a)
        assert task.objective == "fresh"
        # A callback-only Atlas can plan dispatches for a separate worker, but cannot spend unmetered.
        assert await agent.tick(a, task.id) is None
        assert (await agent.get(a, task.id)).status == "queued"


async def test_tool_candidate_requires_real_grant_and_exact_binding(a, allow, now):
    async with Atlas(authorize=allow, clock=lambda: now[0]) as agent:
        key = await goal(agent, a, "A")
        allowed = GoalResources(read_files=["a.txt"], read_apps=["status"])
        allocation = Allocation(goal_id=key, daily_tasks=1, resources=allowed)
        spec = PortfolioPolicy(allocations=[allocation], daily_tasks=1, days=1)
        with pytest.raises(Denied):
            await agent.portfolio.preview(a, spec)
        bindings = {"status": "pinned"}
        token, _ = await agent.portfolio.preview(a, spec, bindings=bindings)
        with pytest.raises(Stale):
            await agent.portfolio.configure(a, spec, expected=token, bindings={"status": "changed"})
        await agent.portfolio.configure(a, spec, expected=token, bindings=bindings)
        for bad in (GoalResources(read_files=["b.txt"]), GoalResources(write_files=["a.txt"])):
            with pytest.raises(Conflict):
                await propose(agent, a, key, "escalate", kind="tool", resources=bad)
        with pytest.raises(ValueError):
            review("mixed", kind="offline", resources=allowed)
        with pytest.raises(ValueError):
            review("missing", kind="tool")
        with pytest.raises(ValueError):
            GoalResources(read_files=["../secret"])
        with pytest.raises(ValueError):
            GoalResources(pages=["https://example.invalid/?secret"])
        await propose(agent, a, key, "read", kind="tool", resources=GoalResources(read_files=["a.txt"]))
        task = await agent.portfolio.dispatch(a)
        assert task.run.scopes == ["workspace"]
        assert (await agent.portfolio.view(a))["recent"][0]["resources"]["read_apps"] == []
        await configure(agent, a, None)
        assert (await agent.goals.view(a, key))[0].resources is None
        assert (await agent.get(a, task.id)).status == "cancelled"


async def test_learning_corrects_strategy_rank_and_request_share_across_restarts(a, allow, now, tmp_path):
    async def answer(messages, info):
        return ModelResponse(parts=[TextPart("verified output")])

    def host(db):
        return Atlas(
            storage=db, authorize=allow, clock=lambda: now[0], model=FunctionModel(answer), verifier=allow
        )

    async with SQLiteStore(tmp_path) as db, host(db) as agent:
        first = await goal(agent, a, "A")
        other = await goal(agent, a, "B")
        await configure(agent, a, policy((first, 3, 3), (other, 3, 2), total=3, requests=5, per_task=4))
        for i in range(3):
            now[0] += 1
            await propose(agent, a, first, f"task {i}")
            task = await agent.portfolio.dispatch(a)
            assert (await agent.tick(a, task.id)).status == "completed"
        current, tasks = await agent.goals.view(a, first)
        snapshot = current.snapshot(tasks)
        assert current.insights["request_estimates"] == {"offline/general": 2}
        await agent.runs.feedback(a, task.id, "show the comparison")
        current, _ = await agent.goals.view(a, first)
        assert current.insights["notes"] == [{"task": task.id, "note": "show the comparison"}]
        assert current.events and current.latest(tasks) is None
        with pytest.raises(Stale):
            await agent.goals.feedback(a, first, task.id, GoalFeedback(rating="helpful"), expected=snapshot)
        with pytest.raises(Conflict):
            await agent.goals.feedback(a, other, task.id, GoalFeedback(rating="helpful"))
        negative = GoalFeedback(rating="unhelpful", note="verify first")
        await agent.goals.feedback(a, first, task.id, negative)
        await agent.goals.feedback(a, first, task.id, negative)
        now[0] += 86400

    async with SQLiteStore(tmp_path) as db, host(db) as agent:
        learned, _ = await agent.goals.view(a, first)
        assert learned.insights["overall"]["samples"] == 3
        assert learned.insights["overall"]["score"] < 0
        assert not learned.insights["request_estimates"]
        assert not (await agent.goals.view(a, other))[0].insights
        await propose(agent, a, other, "other work")

        def alternatives(g, ts):
            result = review("plain")
            result.adjustment.candidates.append(
                Candidate(
                    step=1,
                    kind="offline",
                    objective="double check",
                    reason="reliable",
                    strategy="verify",
                    alternative=True,
                )
            )
            return result

        result, _ = await agent.goals.review(a, first, alternatives)
        assert result.adjustment.candidates[0].objective == "double check"
        view = await agent.portfolio.view(a)
        assert view["goals"][0]["goal_id"] == other and view["next_request_limit"] == 4
        await agent.goals.feedback(a, first, task.id, GoalFeedback(rating="helpful"))
        result, _ = await agent.goals.review(a, first, alternatives)
        assert result.adjustment.candidates[0].objective == "plain"
        view = await agent.portfolio.view(a)
        assert view["goals"][0]["goal_id"] == first
        assert view["goals"][0]["samples"] == 3
        assert view["next_request_limit"] == 2 and view["remaining_requests"] == 5
        dispatched = await agent.portfolio.dispatch(a)
        assert dispatched.objective == "plain"
        assert (await agent.portfolio.view(a))["recent"][0]["request_limit"] == 2
        assert (await agent.tick(a, dispatched.id)).status == "completed"
        await agent.goals.adapt(a, first, False)
        assert not (await agent.goals.view(a, first))[0].insights
        await agent.remove(a, task.id)
        await agent.goals.adapt(a, first, True)
        restored, _ = await agent.goals.view(a, first)
        assert restored.insights["overall"]["samples"] == 3 and task.id not in restored.feedback
        assert not restored.insights["notes"]


def test_learning_cannot_promote_a_write_or_bypass_an_owner_action():
    insights = {"strategies": {"offline/general": {"score": -5}}, "reads": {}}
    alt = Candidate(
        step=1, kind="offline", strategy="verify", objective="alternate", reason="same", alternative=True
    )
    write = Candidate(
        step=1,
        kind="tool",
        objective="write",
        reason="write",
        alternative=True,
        resources=GoalResources(write_files=["file.txt"]),
    )
    plan = review("first").adjustment
    for first, second in (
        (plan.candidates[0], write),
        (plan.candidates[0], alt.model_copy(update={"alternative": False})),
        (plan.candidates[0], alt.model_copy(update={"impact": "low"})),
        (plan.candidates[0].model_copy(update={"kind": "user"}), alt),
        (write, alt),
    ):
        candidate_plan = plan.model_copy(update={"candidates": [first, second]})
        assert optimize(candidate_plan, insights) == candidate_plan


@pytest.mark.parametrize(("reads", "analysts", "minimum"), [(1, 1, 5), (2, 2, 7)])
async def test_team_reserves_only_candidate_reads(a, allow, reads, analysts, minimum):
    async with Atlas(authorize=allow, harness=allow, verifier=allow) as agent:
        key = await goal(agent, a, "reconcile")
        files = ["a.txt", "b.txt", "unused.txt"]
        spec = PortfolioPolicy(
            allocations=[
                Allocation(
                    goal_id=key, daily_tasks=1, resources=GoalResources(read_files=files), cooperate=True
                )
            ],
            days=1,
            daily_tasks=1,
            requests_per_task=5,
            daily_requests=5,
        )
        await configure(agent, a, spec)
        active, _ = await agent.goals.view(a, key)
        assert active.cooperate and "cooperate" not in active.model_dump()
        await propose(
            agent, a, key, "calculate", kind="tool", resources=GoalResources(read_files=files[:reads])
        )
        (item,) = (await agent.portfolio.view(a))["goals"]
        assert (item["analysts"], item["minimum_requests"]) == (analysts, minimum)
        assert bool(await agent.portfolio.dispatch(a)) == (minimum <= 5)
        await configure(agent, a, None)
        assert not (await agent.goals.view(a, key))[0].cooperate
