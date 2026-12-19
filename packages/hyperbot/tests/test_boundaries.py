import asyncio

import pytest

from hyperbot import (
    AccessContext,
    Atlas,
    Conflict,
    ContinuousLearning,
    Denied,
    HyperBot,
    Receipt,
    ResearchSupervisor,
    Stale,
)
from hyperbot.adapters.functions import FunctionDelivery
from hyperbot.supervisor.journal import MemoryJournal

rule = dict(id="value", source="db", version="1", range="all")
goal = dict(id="task", text="show value", requires=["value"])
fact = dict(source="db", version="1", range="all", status="verified", ref="r", summary="1", complete=True)


async def test_credentials(a, allow):
    ctx = AccessContext(identity=a.identity, scope_id=a.scope_id, credential="Bearer private-example")
    assert "private-example" not in repr(ctx) and "credential" not in ctx.model_dump()
    async with Atlas(authorize=allow) as s:
        with pytest.raises(Denied):
            await s.submit(ctx, "test", "log private-example")
        assert await s.list(a) == []


async def test_lost_grant(a, allow):
    permitted = True

    def withdraw(_):
        nonlocal permitted
        permitted = False
        return {"kind": "plan", "steps": ["x"]}

    async with Atlas(authorize=lambda *args: permitted, planner=withdraw) as s:
        await s.submit(a, "test", "test")
        result = await s.tick(a)
        assert result.status == "blocked" and not result.steps
        with pytest.raises(Denied):
            await s.get(a, "test")


async def test_offline_delegation(a, allow, now):
    async with Atlas(
        authorize=allow,
        clock=lambda: now[0],
        planner=lambda p: (
            {"kind": "plan", "steps": ["a"]}
            if not p["steps"]
            else {"kind": "read", "reason": "private", "tool": "data"}
        ),
    ) as s:
        with pytest.raises(Denied):
            await s.submit(a, "test", "read", delegated=True)
        await s.submit(a, "test", "read", delegated=True, deadline=now[0] + 500)
        assert (await s.drain(a)).status == "blocked"


async def test_member_checkpoint(a, allow, now):
    calls = []

    def member(job):
        calls.append(job["member"])
        if job["member"] == "b" and calls.count("b") == 1:
            raise ConnectionError
        return "ok"

    def planner(p):
        if not p["steps"]:
            return dict(kind="plan", steps=["check"])
        return dict(kind="delegate", jobs=[dict(member=x, task="test") for x in ("a", "b")])

    async with Atlas(
        authorize=allow, clock=lambda: now[0], members=dict(a=member, b=member), planner=planner
    ) as s:
        await s.submit(a, "job", "check")
        await s.tick(a)
        assert (await s.tick(a)).due > now[0]
        now[0] += 6
        assert len((await s.tick(a)).history) == 2
        assert calls.count("a") == 1 and calls.count("b") == 2


async def test_stale_review(a, allow):
    started, release = asyncio.Event(), asyncio.Event()

    async def reviewer(packet):
        started.set()
        await release.wait()
        return dict(passed=True)

    async with ResearchSupervisor(authorize=allow, reviewer=reviewer) as sup:
        x = await sup.open(a, goal, [rule])
        task = asyncio.create_task(x.check("one"))
        await asyncio.wait_for(started.wait(), 2)
        await x.append("goal-change", {})
        release.set()
        assert not (await task).allowed


async def test_shadow(a, allow):
    sent = []

    def send(body, key):
        sent.append(key)
        return Receipt(key=key, confirmed=True)

    async with ResearchSupervisor(authorize=allow, mode="shadow") as sup:
        x = await sup.open(a, goal, [rule])
        verdict, receipt = await x.guarded("publish", "one", "op", FunctionDelivery(send))
        assert not verdict.allowed and receipt.confirmed
        assert sent == ["op"]
        with pytest.raises(Denied):
            await x.commit("one", None, "alt")


async def test_journal_and_guard(a, allow):
    journal = MemoryJournal()
    journal.append("milestone", value="complete")
    async with ResearchSupervisor(authorize=allow) as sup:
        x = await sup.open(a, goal, [rule])
        x.attach(journal, allow, lambda *_: fact, classify=lambda _: "value")
        with pytest.raises(Conflict):
            await x.guard_batch([dict(kind="read", key="value"), dict(kind="write")])
        with pytest.raises(Denied):
            await x.guard_batch([dict(kind="publish", text="one")])
        assert (await x.progress())["missing"] == ["value"]


async def test_timeout(a, allow):
    async def pause(_):
        await asyncio.sleep(1)
        return {"passed": True}

    async with ResearchSupervisor(authorize=allow, reviewer=pause, deadline=0.01) as sup:
        x = await sup.open(a, goal, [rule])
        assert (await x.check("one")).code == "REVIEW_TIMEOUT"
        assert (await x.check("one")).code == "BUDGET_EXHAUSTED"


async def test_no_repair_for_revoked_fact(a, allow):
    async with ResearchSupervisor(
        authorize=allow, readers={"value": lambda _: fact | {"status": "revoked"}}
    ) as sup:
        x = await sup.open(a, goal, [rule])
        await x.collect()
        assert not await x.repair_once()
        with pytest.raises(Denied):
            await x.collect()


async def test_sections(a, allow):
    async with ResearchSupervisor(authorize=allow, readers={"value": lambda _: fact}) as sup:
        sections = await sup.sections(a, goal, [rule], dict(first=[], second=[]))
        await sections["first"].collect()
        assert (await sections["first"].check(await sections["first"].summarize())).allowed
        assert not (await sections["second"].check("one")).allowed


async def test_withdrawn_context(a, allow):
    async with HyperBot(
        agent=Atlas(executor=lambda _: "report", verifier=allow),
        supervisor=ResearchSupervisor(),
        authorize=allow,
        learning=ContinuousLearning(),
    ) as bot:
        await bot.learning.remember(a, dict(topic="language", value="English"))
        result = await bot.run(access=a, request_id="x", objective="report", simple=True)
        assert result.delivery == "ready"
        await bot.learning.forget(a, "language")
        with pytest.raises(Denied):
            await bot.commit(a, result, FunctionDelivery(allow))


async def test_old_goal(a, allow):
    async with HyperBot(
        agent=Atlas(executor=lambda _: "ok", verifier=allow),
        supervisor=ResearchSupervisor(),
        authorize=allow,
    ) as bot:
        old = await bot.run(access=a, request_id="x", objective="first", simple=True)
        await bot.run(access=a, request_id="x", objective="second", simple=True, revision=2)
        with pytest.raises(Stale):
            await bot.commit(a, old, FunctionDelivery(allow))


async def test_manual_resolution(a, allow):
    data = [None]
    async with HyperBot(
        agent=Atlas(executor=lambda _: "[value / r] 1", verifier=allow),
        supervisor=ResearchSupervisor(readers={"value": lambda _: data[0]}),
        authorize=allow,
    ) as bot:
        kwargs = dict(access=a, request_id="x", objective="report", evidence=[rule])
        first = await bot.run(**kwargs)
        assert first.delivery == "paused" and first.usage["repairs"] == 1
        data[0] = fact
        await (await bot.session(a, first.task_id)).collect()
        resumed = await bot.run(**kwargs)
        assert resumed.delivery == "ready" and resumed.usage["repairs"] == 1
