import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai_harness.planning import PlanItem, TaskStatus

from hyperbot import Atlas, Attention, Conflict, Denied, Routines, SQLiteStore, Stale
from hyperbot.atlas.routines import EventQueueFull, Signal
from hyperbot.goal_events import Adjustment, Candidate
from hyperbot.goals import GoalPlan, GoalReplan, GoalReview, Milestone, ReviewSchedule

PLAN = GoalPlan(milestones=[Milestone(name="MVP", criterion="verify delivery")])
REVIEW = GoalReview(assessment="missing evidence", action="prepare release checklist")


async def draft(agent, a):
    goals = agent.goals
    key = (await goals.draft(a, "Release", PLAN)).id
    await goals.manage(a, key, "confirm")
    return key


def render(goal, result):
    return f"{goal.title}: {result.assessment}"


async def test_calendar_restart_coalesces_and_offers_require_consent(a, allow, now, tmp_path):
    now[0] = datetime(2030, 1, 6, 23, tzinfo=UTC).timestamp()  # Monday 07:00 Beijing
    weekly = ReviewSchedule(at=540, weekday=0)
    due = now[0] + 7200
    analyze = AsyncMock(return_value=REVIEW)

    async with SQLiteStore(tmp_path) as db, Atlas(storage=db, authorize=allow, clock=lambda: now[0]) as agent:
        goals = agent.goals
        key = await draft(agent, a)
        assert await goals.tick(a, analyze, render) is None
        assert (await goals.schedule(a, key, weekly)).schedule.due == due
        assert await goals.tick(a, analyze, render) is None
        analyze.assert_not_called()

    now[0] = due + 14 * 86400
    async with SQLiteStore(tmp_path) as db, Atlas(storage=db, authorize=allow, clock=lambda: now[0]) as agent:
        goals = agent.goals
        outcomes = await asyncio.gather(*(goals.tick(a, analyze, render) for _ in range(3)))
        assert len([item for item in outcomes if item]) == 1
        analyze.assert_awaited_once()
        assert not await agent.list(a)
        goal, _ = await goals.view(a, key)
        assert goal.schedule.due == now[0] + 7 * 86400 and goal.offer is None
        assert len(goal.reports) == 1 and goal.reports[0].scheduled
        assert len(await agent.messages(a)) == 1
        _, offer = await goals.review(a, key, analyze, reuse=True)
        analyze.assert_awaited_once()
        assert offer.expires == now[0] + 600
        task = await goals.execute(a, key, offer.id)
        assert task.objective == REVIEW.action and not task.run.scopes
        with pytest.raises(Conflict):
            await goals.execute(a, key, offer.id)


async def test_scheduled_review_stale_work_and_revocation(a, allow, now):
    async with Atlas(authorize=allow, clock=lambda: now[0]) as agent:
        goals = agent.goals
        key = await draft(agent, a)
        timer = ReviewSchedule(at=600)
        row = await goals.schedule(a, key, timer)
        now[0] = row.schedule.due
        task = await agent.submit(a, "t", "external")
        await goals.link(a, key, task.id)

        async def change(*args):
            await agent.cancel(a, task.id)
            return REVIEW

        assert await goals.tick(a, change, render) is None
        assert not await agent.messages(a)
        now[0] += 60

        async def revoke(*args):
            await goals.schedule(a, key, None)
            return REVIEW

        with pytest.raises(Stale):
            await goals.tick(a, revoke, render)
        assert not await agent.messages(a)
        assert not (await goals.view(a, key))[0].reports
        assert await goals.tick(a, change, render) is None


async def test_pending_work_mutes_actions_and_delayed_notice_rechecks_state(a, allow, now):
    async with Atlas(authorize=allow, clock=lambda: now[0]) as agent:
        goals = agent.goals
        routines = Routines(storage=agent.storage, authorize=allow, clock=agent.clock)
        await routines.configure(a, Attention(start=0, end=480))
        key = await draft(agent, a)
        await agent.submit(a, "t", "existing work")
        await goals.link(a, key, "t")
        now[0] = (await goals.schedule(a, key, ReviewSchedule(at=420))).schedule.due
        record = await goals.tick(a, lambda *_: REVIEW, render)
        assert not record.review.action
        (msg,) = await agent.messages(a)

        async def allowed():
            return routines.deliverable(a.owner, await agent.storage.task_state(a.owner), msg)

        assert not await allowed()
        now[0] += 3600
        assert await allowed()
        await agent.cancel(a, "t")
        assert not await allowed()
        await agent.remove(a, "t")
        assert not await agent.messages(a)
        assert not (await goals.view(a, key))[0].reports


async def test_review_retry_lease_history_and_completion(a, allow, now):
    async with Atlas(
        authorize=allow, clock=lambda: now[0], harness=AsyncMock(return_value="ok"), verifier=allow
    ) as agent:
        goals = agent.goals
        key = await draft(agent, a)
        await agent.submit(a, "t", "proof")
        await agent.tick(a)
        await goals.link(a, key, "t")
        now[0] = (await goals.schedule(a, key, ReviewSchedule(at=540))).schedule.due
        bad = REVIEW.model_copy(update={"evidence": ["another-owner"]})
        with pytest.raises(Conflict):
            await goals.tick(a, lambda *_: bad, render)
        assert not await agent.messages(a)
        assert await goals.tick(a, lambda *_: REVIEW, render) is None
        now[0] += 300
        for _ in range(8):
            assert await goals.tick(a, lambda *_: REVIEW, render)
            goal, _ = await goals.view(a, key)
            assert goal.schedule.failures == 0
            now[0] = goal.schedule.due
        assert len(goal.reports) == 6
        await goals.manage(a, key, "pause")
        assert await goals.tick(a, lambda *_: REVIEW, render) is None
        resumed = await goals.manage(a, key, "resume")
        assert resumed.schedule.due > now[0]
        assert not (await goals.accept(a, key, 1, "t")).schedule
        await goals.manage(a, key, "complete")
        now[0] += 86400
        assert await goals.tick(a, lambda *_: REVIEW, render) is None


async def test_review_permission_rechecked_before_commit_and_offers_expire(a, now):
    denied = set()

    def authorize(_, op, details):
        return op not in denied

    async with Atlas(authorize=authorize, clock=lambda: now[0]) as agent:
        goals = agent.goals
        key = await draft(agent, a)
        now[0] = (await goals.schedule(a, key, ReviewSchedule(at=540, weekday=2))).schedule.due

        async def revoked(*_):
            denied.add("goal_review")
            return REVIEW

        with pytest.raises(Denied):
            await goals.tick(a, revoked, render)
        assert not await agent.messages(a)
        denied.clear()
        now[0] += 300
        await goals.tick(a, lambda *_: REVIEW, render)
        now[0] += 86401
        fresh = AsyncMock(return_value=GoalReview(assessment="check the release", action=""))
        _, offer = await goals.review(a, key, fresh, reuse=True)
        fresh.assert_awaited_once()
        assert offer is None


async def test_review_lease_can_recover_after_interrupted_model(a, allow, now):
    async with Atlas(authorize=allow, clock=lambda: now[0]) as agent:
        goals = agent.goals
        first = await draft(agent, a)
        second = await draft(agent, a)
        await goals.schedule(a, second, ReviewSchedule(at=541))
        now[0] = (await goals.schedule(a, first, ReviewSchedule(at=540))).schedule.due
        with pytest.raises(asyncio.CancelledError):
            await goals.tick(a, AsyncMock(side_effect=asyncio.CancelledError), render)
        assert not goals.due(await agent.storage.task_state(a.owner))
        now[0] += 60
        await goals.tick(a, lambda *_: REVIEW, render)
        now[0] += 60
        await goals.tick(a, lambda *_: REVIEW, render)
        assert [msg["task"] for msg in await agent.messages(a)] == [second, first]


async def test_goal_atomic_grant_pause_restart_and_evidence_removal(a, allow, now, tmp_path):
    calls = []

    async def answer(messages, info):
        calls.append(messages)
        return ModelResponse(parts=[TextPart("verified checklist")])

    def host(db):
        return Atlas(
            storage=db, authorize=allow, clock=lambda: now[0], model=FunctionModel(answer), verifier=allow
        )

    async with SQLiteStore(tmp_path) as db, host(db) as agent:
        goals = agent.goals
        key = await draft(agent, a)
        _, offer = await goals.review(a, key, lambda *_: REVIEW)
        assert not await agent.list(a)

    async with SQLiteStore(tmp_path) as db, host(db) as agent:
        goals = agent.goals
        outcomes = await asyncio.gather(
            *(goals.execute(a, key, offer.id) for _ in range(2)), return_exceptions=True
        )
        assert sum(isinstance(item, Conflict) for item in outcomes) == 1
        (task,) = await agent.list(a)
        assert task.id == offer.id and task.deadline == now[0] + 86400
        assert task.delegated and not task.run.scopes
        await goals.manage(a, key, "pause")
        with pytest.raises(Conflict):
            await agent.resume(a, task.id)
        assert await agent.tick(a) is None and not calls
        await goals.manage(a, key, "resume")
        with pytest.raises(Conflict):
            await goals.accept(a, key, 1, task.id)
        result = await agent.tick(a)
        assert result.status == "completed" and len(calls) == 1
        info, tasks = await goals.view(a, key)
        assert not info.ready and tasks[task.id].result == "verified checklist"
        with pytest.raises(Conflict):
            await goals.manage(a, key, "complete")
        await goals.accept(a, key, 1, task.id)
        assert (await goals.manage(a, key, "complete")).status == "completed"

    async with SQLiteStore(tmp_path) as db, host(db) as agent:
        assert (await agent.goals.view(a, key))[0].status == "completed"
        await agent.remove(a, task.id)
        info, tasks = await agent.goals.view(a, key)
        assert info.status == "paused" and not info.ready and not tasks


async def test_review_expiry_revision_and_external_links(a, allow, now):
    async with Atlas(authorize=allow, clock=lambda: now[0]) as agent:
        goals = agent.goals
        key = await draft(agent, a)
        _, old = await goals.review(a, key, lambda *_: REVIEW)
        now[0] += 601
        with pytest.raises(Stale):
            await goals.execute(a, key, old.id)

        async def concurrent_change(*args):
            await goals.manage(a, key, "pause")
            return REVIEW

        with pytest.raises(Stale):
            await goals.review(a, key, concurrent_change)
        await goals.manage(a, key, "resume")
        _, offer = await goals.review(a, key, lambda *_: REVIEW)
        task = await agent.submit(a, "external", "manual task")
        await goals.link(a, key, task.id)
        await goals.manage(a, key, "pause")
        assert (await agent.get(a, task.id)).status == "queued"
        await goals.manage(a, key, "resume")
        await agent.cancel(a, task.id)
        with pytest.raises(Stale):
            await goals.execute(a, key, offer.id)
        with pytest.raises(Conflict):
            await goals.accept(a, key, 1, task.id)
        _, empty = await goals.review(a, key, lambda *_: GoalReview(assessment="wait", action=""))
        assert empty is None


async def test_goal_respects_grant_and_inspection_permissions(a):
    blocked = set()
    async with Atlas(authorize=lambda _, op, __: op not in blocked) as agent:
        key = await draft(agent, a)
        goals = agent.goals
        _, offer = await goals.review(a, key, lambda *_: REVIEW)
        blocked.add("grant")
        with pytest.raises(Denied):
            await goals.execute(a, key, offer.id)
        assert not await agent.list(a)
        blocked.clear()
        await goals.execute(a, key, offer.id)
        blocked.add("inspect")
        with pytest.raises(Denied):
            await goals.view(a, key)


def replan(*_):
    return GoalReplan(
        assessment="release at risk",
        adjustment=Adjustment(
            relevant=True,
            reason="build changed",
            steps=[
                PlanItem(id="check", content="Check build failure"),
                PlanItem(id="release", content="Sign off", depends_on=["check"]),
            ],
            candidates=[
                Candidate(kind="user", step=2, objective="verify build", reason="needs approval"),
                Candidate(kind="offline", step=1, objective="list failure modes", reason="speed up triage"),
            ],
        ),
    )


async def test_event_merge_recovery_and_exact_candidate_approval(tmp_path, a, allow, now):
    async with SQLiteStore(tmp_path) as db, Atlas(storage=db, authorize=allow, clock=lambda: now[0]) as agent:
        goals = agent.goals
        key = await draft(agent, a)
        routines = Routines(storage=db, authorize=allow, clock=agent.clock)
        signal = Signal(id="1", topic="hook.ci", text="build changed", value=2)
        assert await routines.publish(a, signal) == 0
        await goals.watch(a, key, ["hook.ci"])
        assert routines.live(await db.task_state(a.owner))
        other = a.model_copy(update={"scope_id": "someone_else"})
        assert not await routines.publish(other, signal)
        assert not await routines.publish(a, signal.model_copy(update={"topic": "hook.ci-other"}))
        assert await routines.publish(a, signal) == 1
        assert not await routines.publish(a, signal)
        now[0] += 29
        assert await goals.update(a, key, "1", "release moved up")
        assert not await goals.update(a, key, "1", "duplicate")
        assert not await goals.tick(a, replan, render)

    now[0] += 1
    async with SQLiteStore(tmp_path) as db, Atlas(storage=db, authorize=allow, clock=lambda: now[0]) as agent:
        goals = agent.goals
        evaluate = AsyncMock(return_value=replan())
        await asyncio.gather(*(goals.tick(a, evaluate, render) for _ in range(3)))
        evaluate.assert_awaited_once()
        goal, tasks = await goals.view(a, key)
        report = goal.latest(tasks)
        assert report and not tasks and not goal.offer and not goal.events
        assert [e.source for e in report.events] == ["hook.ci", "owner"]
        assert report.events[0].value == 2
        assert report.review.adjustment.steps[1].depends_on == ["check"]
        assert goal.plan == PLAN and not goal.accepted
        with pytest.raises(Conflict):
            await goals.choose(a, key, goal.revision, 1)
        with pytest.raises(Stale):
            await goals.choose(a, key, goal.revision - 1, 2)
        offer = await goals.choose(a, key, goal.revision, 2)
        assert offer.objective == "list failure modes" and not await agent.list(a)
        await goals.update(a, key, "2", "new blocker")
        with pytest.raises(Stale):
            await goals.execute(a, key, offer.id)
        with pytest.raises(Stale):
            await goals.choose(a, key, goal.revision, 2)
        now[0] += 899
        assert not await goals.tick(a, evaluate, render)
        now[0] += 1
        assert await goals.tick(a, evaluate, render)
        new, _ = await goals.view(a, key)
        offer = await goals.choose(a, key, new.revision, 2)
        task = await goals.execute(a, key, offer.id)
        assert not task.run.scopes and task.objective == offer.objective
        await agent.pause(a, task.id)
        now[0] += 900
        report = await goals.tick(a, evaluate, render)
        assert report.events[0].text == "paused"
        assert [c.kind for c in report.review.adjustment.candidates] == ["user"]


async def test_event_snapshot_race_and_calendar_coalescing(a, allow, now):
    async with Atlas(authorize=allow, clock=lambda: now[0]) as agent:
        goals = agent.goals
        key = await draft(agent, a)
        await goals.watch(a, key, [])
        timer = (await goals.schedule(a, key, ReviewSchedule(at=540))).schedule
        await agent.submit(a, "external", "analysis")
        await goals.link(a, key, "external")
        now[0] += 30

        async def concurrent(*_):
            await agent.cancel(a, "external")
            await goals.update(a, key, "1", "revise")
            return replan()

        assert not await goals.tick(a, concurrent, render)
        assert not await agent.messages(a)
        goal, _ = await goals.view(a, key)
        assert [e.text for e in goal.events] == ["cancelled", "revise"]
        now[0] += 60
        report = await goals.tick(a, replan, render)
        assert report.events == goal.events
        assert (await goals.view(a, key))[0].schedule.due == timer.due
        await goals.update(a, key, "2", "material change")
        now[0] = timer.due
        report = await goals.tick(a, replan, render)
        assert report.events[0].id == "2"
        assert not await goals.tick(a, replan, render)
        assert (await goals.view(a, key))[0].schedule.due == timer.due + 86400
        await agent.remove(a, "external")
        assert not (await goals.view(a, key))[0].reports
        assert not await agent.messages(a)


async def test_owner_change_cannot_be_ignored_and_failures_keep_events_for_retry(a, allow, now):
    async with Atlas(authorize=allow, clock=lambda: now[0]) as agent:
        goals = agent.goals
        key = await draft(agent, a)
        await goals.watch(a, key, [])
        await goals.update(a, key, "1", "new release date")
        ignored = GoalReplan(
            assessment="no effect",
            adjustment=Adjustment(relevant=False, reason="unrelated", steps=[], candidates=[]),
        )
        now[0] += 30
        for failures, delay in enumerate([300, 600, 86400], 1):
            with pytest.raises(Conflict):
                await goals.tick(a, lambda *_: ignored, render)
            goal, _ = await goals.view(a, key)
            assert not goal.reports and not goal.watch.lease and goal.watch.failures == failures
            assert goal.events[0].text == "new release date"
            now[0] += delay - 1
            assert not await goals.tick(a, replan, render)
            now[0] += 1
        await goals.update(a, key, "2", "new budget")
        report = await goals.tick(a, replan, render)
        assert [e.id for e in report.events] == ["1", "2"]
        goal, _ = await goals.view(a, key)
        assert not goal.watch.failures and not goal.events
        assert len(await agent.messages(a)) == 1


async def test_deferred_goal_changes_recheck_evidence_in_write_transaction(a, allow):
    async with Atlas(authorize=allow) as agent:
        goals = agent.goals
        key = await draft(agent, a)
        await goals.watch(a, key, [])
        goal, tasks = await goals.view(a, key)
        snapshot = goal.snapshot(tasks)
        await goals.update(a, key, "event", "deadline changed")
        with pytest.raises(Stale):
            await goals.schedule(a, key, ReviewSchedule(at=540), expected=snapshot)
        with pytest.raises(Stale):
            await goals.manage(a, key, "delete", expected=snapshot)
        with pytest.raises(Stale):
            await goals.watch(a, key, None, expected=snapshot)
        assert (await goals.view(a, key))[0].events[0].text == "deadline changed"


async def test_manual_replan_consumes_batch_and_candidates_expire(a, allow, now):
    async with Atlas(authorize=allow, clock=lambda: now[0]) as agent:
        goals = agent.goals
        key = await draft(agent, a)
        await goals.watch(a, key, [])
        await goals.update(a, key, "1", "additional requirement")
        evaluate = AsyncMock(return_value=replan())
        review, offer = await goals.review(a, key, evaluate)
        assert review.adjustment and not offer
        goal, tasks = await goals.view(a, key)
        assert not goal.events and goal.latest(tasks).events[0].id == "1"
        now[0] += 30
        assert not await goals.tick(a, evaluate, render)
        assert not await agent.messages(a)
        assert (await goals.review(a, key, evaluate, reuse=True))[0] == review
        evaluate.assert_awaited_once()
        now[0] = goal.latest(tasks).at + 86400
        with pytest.raises(Stale):
            await goals.choose(a, key, goal.revision, 2)
        assert not await agent.list(a)
        await goals.review(a, key, evaluate, reuse=True)
        assert evaluate.await_count == 2


async def test_unrelated_hook_is_silent_and_backpressure_preserves_queue(a, allow, now):
    async with Atlas(authorize=allow, clock=lambda: now[0]) as agent:
        goals = agent.goals
        key = await draft(agent, a)
        routines = Routines(storage=agent.storage, authorize=allow, clock=agent.clock)
        await goals.watch(a, key, ["hook.ci"])
        signal = Signal(topic="hook.ci", id="1", text="another project")
        await goals.manage(a, key, "pause")
        assert not await routines.publish(a, signal)
        await goals.manage(a, key, "resume")
        assert await routines.publish(a, signal)
        now[0] += 30
        ignored = GoalReplan(
            assessment="no effect",
            adjustment=Adjustment(relevant=False, reason="unrelated", steps=[], candidates=[]),
        )
        renderer = AsyncMock()
        assert not await goals.tick(a, lambda *_: ignored, renderer)
        renderer.assert_not_called()
        goal, _ = await goals.view(a, key)
        assert not goal.events and not goal.reports and not await agent.messages(a)
        assert not await routines.publish(a, signal)
        for i in range(12):
            await goals.update(a, key, str(i), "event")
        with pytest.raises(EventQueueFull):
            await routines.publish(a, signal.model_copy(update={"id": "2"}))
        assert len((await goals.view(a, key))[0].events) == 12
        now[0] += 900

        async def disable(*_):
            await goals.watch(a, key, None)
            return replan()

        with pytest.raises(Stale):
            await goals.tick(a, disable, render)
        assert not await goals.tick(a, replan, render)
        assert not await agent.messages(a)


@pytest.mark.parametrize(
    "step",
    [
        PlanItem(content="already done", status=TaskStatus.completed),
        PlanItem(content="blocked", status=TaskStatus.blocked),
        PlanItem(content="missing", depends_on=["unknown"]),
    ],
)
def test_invalid_or_unavailable_plan_step_never_executable(step):
    with pytest.raises(ValueError):
        Adjustment(
            relevant=True,
            reason="test",
            steps=[step],
            candidates=[Candidate(kind="offline", objective="execute", reason="test", step=1)],
        )
