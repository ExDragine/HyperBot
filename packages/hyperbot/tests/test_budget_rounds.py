"""Durable hosted Atlas budgets across retries, restarts and owner-authorized resumes."""

import pytest

from hyperbot import AgentRun, Atlas, Conflict, Denied, SQLiteStore, Stale


async def test_manual_round_survives_restart_and_preserves_all_counters(tmp_path, a, allow):
    seen = []

    async def work(turn):
        limits = turn.remaining_limits()
        seen.append((limits.request_limit, limits.tool_calls_limit))
        await turn.charge("requests", 1)
        await turn.charge("tools", 1, category="direct")
        for kind in ("requests", "tools"):
            with pytest.raises(Denied, match="budget exhausted"):
                await turn.charge(kind, 1)
        if len(seen) == 1:
            raise Denied("review")
        return "ok"

    def service():
        return Atlas(
            harness=work,
            authorize=allow,
            verifier=allow,
            request_limit=1,
            tool_limit=1,
            storage=SQLiteStore(tmp_path),
        )

    async with service() as agent:
        await agent.submit(a, "task", "run", run=AgentRun(origin="chat"))
        blocked = await agent.tick(a)
        assert blocked.status == "blocked"
        with pytest.raises(Stale):
            await agent.resume(a, "task", expected_revision=blocked.revision - 1)
        assert await agent.get(a, "task") == blocked
        await agent.resume(a, "task", expected_revision=blocked.revision)
        failed = await agent.tick(a)
        assert (failed.status, failed.reason) == ("failed", "step budget")
        assert not (await agent.trace(a, "task"))["budget_rounds"]
        with pytest.raises(Stale):
            await agent.resume(a, "task", renewal_id="event", expected_revision=blocked.revision)
        queued = await agent.resume(a, "task", renewal_id="event", expected_revision=failed.revision)
        with pytest.raises(Conflict):
            await agent.resume(a, "task", renewal_id="next", expected_revision=queued.revision)

    async with service() as agent:
        done = await agent.tick(a)
        assert seen == [(1, 1), (1, 1)]
        assert done.status == "completed" and done.calls == 2
        trace = await agent.trace(a, "task")
        assert trace["harness_usage"] == {"requests": 2, "tools": 2, "tool_slots": {"direct": 2}}
        (baseline,) = trace["budget_rounds"]
        assert baseline["revision"] == queued.revision and baseline["id"] != "event"
        assert baseline["calls"] == baseline["requests"] == baseline["tools"] == 1
        with pytest.raises(Conflict):
            await agent.resume(a, "task", renewal_id="next", expected_revision=done.revision)


async def test_manual_round_is_authorized_once_and_keeps_background_daily_cap(a, allow, now):
    grants = []

    def authorize(access, action, details):
        if action != "renew_budget":
            return True
        grants.append(details)
        return len(grants) > 1

    async def work(turn):
        await turn.charge("requests", turn.host.request_limit)
        raise Denied("review")

    async with Atlas(
        harness=work,
        authorize=authorize,
        verifier=allow,
        request_limit=2,
        daily_limit=1,
        clock=lambda: now[0],
    ) as agent:
        await agent.submit(
            a,
            "task",
            "run",
            run=AgentRun(origin="background"),
            delegated=True,
            deadline=now[0] + 60,
        )
        task = await agent.tick(a)
        with pytest.raises(Denied, match="renew_budget"):
            await agent.resume(a, "task", renewal_id="event", expected_revision=task.revision)
        assert await agent.get(a, "task") == task
        await agent.resume(a, "task", renewal_id="event", expected_revision=task.revision)
        blocked = await agent.tick(a)
        assert blocked.status == "blocked" and blocked.calls == 1
        with pytest.raises(Conflict, match="duplicate"):
            await agent.resume(a, "task", renewal_id="event", expected_revision=blocked.revision)
        assert grants[0]["request_id"] == grants[-1]["request_id"]
        assert len((await agent.trace(a, "task"))["budget_rounds"]) == 1
        now[0] += 61
        with pytest.raises(Conflict):
            await agent.resume(a, "task", renewal_id="another", expected_revision=blocked.revision)
        assert (await agent.tick(a)).status == "expired"


@pytest.mark.parametrize(
    "run",
    [
        AgentRun(origin="routine"),
        AgentRun(origin="background", caller="parent"),
        AgentRun(origin="background", source="schedule"),
        AgentRun(origin="workflow"),
    ],
)
async def test_automated_or_child_runs_cannot_renew(a, allow, run):
    async with Atlas(harness=allow, authorize=allow, verifier=allow) as agent:
        await agent.submit(a, "task", "run", run=run)
        paused = await agent.pause(a, "task")
        with pytest.raises(Conflict):
            await agent.resume(a, "task", renewal_id="event", expected_revision=paused.revision)
        assert await agent.get(a, "task") == paused
        assert not (await agent.trace(a, "task"))["budget_rounds"]
        assert (await agent.resume(a, "task")).status == "queued"
