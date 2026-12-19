import asyncio

import pytest
from conftest import user

from hyperbot import Atlas, Conflict, Denied, Receipt, SQLiteStore, Stale, Unconfirmed
from hyperbot.adapters.functions import FunctionDelivery


async def test_restart(tmp_path, a, allow):
    def plan(p):
        if not p["steps"]:
            return dict(kind="plan", steps=["one"])
        if not p["answers"]:
            return dict(kind="ask", questions=[dict(id="x", question="value?")])
        if not p["notes"]:
            return dict(kind="advance", note=p["answers"]["x"])
        return dict(kind="finish", result=p["notes"][0])

    def service(db):
        return Atlas(planner=plan, verifier=lambda p: p["result"] == "42", storage=db, authorize=allow)

    async with SQLiteStore(tmp_path) as db:
        s = service(db)
        t = await s.submit(a, "id", "answer", notify="all")
        assert await s.submit(a, "id", "answer", notify="all") == t
        with pytest.raises(Conflict):
            await s.submit(a, "id", "changed")
        assert (await s.drain(a)).status == "waiting"
        assert await s.list(user("two")) == []
    async with SQLiteStore(tmp_path) as db:
        s = service(db)
        with pytest.raises(Conflict):
            await s.answer(a, "id", {"y": "2"})
        await s.answer(a, "id", {"x": "42"})
        assert (await s.drain(a)).result == "42"
        assert len(await s.messages(a)) == 2
        await s.remove(a, "id")
        assert not await s.list(a)


async def test_read_and_members(a, allow):
    def plan(p):
        return [
            dict(kind="plan", steps=["one"]),
            dict(kind="read", tool="fetch", reason="count"),
            dict(kind="delegate", jobs=[dict(member=k, task="check") for k in ("a", "b")]),
            dict(kind="advance", note="ok"),
            dict(kind="finish", result="done"),
        ][p["calls"]]

    async with Atlas(
        planner=plan,
        verifier=allow,
        mode="suggest",
        authorize=allow,
        tools={"fetch": lambda args, key: dict(key=key, status="succeeded", summary="42")},
        members={"a": lambda x: "a", "b": lambda x: "b"},
    ) as s:
        await s.submit(a, "work", "check")
        r = await s.drain(a)
        assert r.status == "completed" and len(r.history) == 3
        assert len((await s.trace(a, "work"))["assignments"]) == 2


async def test_read_recovery(a, allow):
    actions = []

    def lost(_, key):
        actions.append(key)
        raise ConnectionError

    decision = dict(decision="run", reason="check", action=dict(kind="read", tool="read", reason="check"))
    async with Atlas(
        tools={"read": lost},
        lookup=lambda _, key: dict(key=key, status="succeeded", summary="ok"),
        mode="suggest",
        authorize=allow,
    ) as s:
        with pytest.raises(ConnectionError):
            await s.report(a, "t", "c", decision=decision)
        assert (await s.report(a, "t", "c", decision=decision))["state"] == "completed"
        assert len(actions) == 1
        with pytest.raises(Conflict):
            await s.report(a, "t", "d", decision=decision)


async def test_control_during_step(a, allow):
    started, release = asyncio.Event(), asyncio.Event()

    async def plan(_):
        started.set()
        await release.wait()
        return dict(kind="plan", steps=["work"])

    async with Atlas(planner=plan, authorize=allow) as s:
        await s.submit(a, "id", "test")
        work = asyncio.create_task(s.tick(a))
        await asyncio.wait_for(started.wait(), 2)
        assert await s.tick(a) is None
        await s.pause(a, "id")
        release.set()
        with pytest.raises(Stale):
            await work
        assert (await s.resume(a, "id")).status == "queued"
        assert (await s.cancel(a, "id")).status == "cancelled"


async def test_retry_expiry_and_denial(a, allow, now):
    async with Atlas(
        clock=lambda: now[0], planner=lambda _: (_ for _ in ()).throw(TimeoutError()), authorize=allow
    ) as s:
        await s.submit(a, "t", "t", deadline=now[0] + 3)
        r = await s.tick(a)
        assert r.due == now[0] + 5
        now[0] += 4
        assert (await s.tick(a)).status == "expired"
        s.authorize = lambda *_: None
        with pytest.raises(Denied):
            await s.list(a)


async def test_watch_and_inbox(a, allow, now):
    edge = [True]
    deliveries = []

    def lose(body, key):
        deliveries.append(key)
        return Receipt(key=key, confirmed=False)

    channel = FunctionDelivery(lose, lambda key: Receipt(key=key, confirmed=True))
    async with Atlas(
        authorize=allow, clock=lambda: now[0], observers={"probe": lambda: edge[0]}, inbox=channel
    ) as s:
        d = await s.preview(a, "c", dict(kind="watch", label="news", target="probe", due=now[0], interval=5))
        with pytest.raises(Denied):
            await s.confirm(a, "other", d["id"], d["signature"])
        await s.confirm(a, "c", d["id"], d["signature"])
        assert await s.pulse(a) == 1
        now[0] += 6
        assert await s.pulse(a) == 0
        with pytest.raises(Unconfirmed):
            await s.flush(a)
        assert (await s.flush(a)).confirmed and len(deliveries) == 1
        m = (await s.messages(a))[0]
        await s.mark_read(a, m["id"])
        assert not await s.messages(a, True)
        assert (await s.locate(a, m["id"]))["read"]
        await s.revise(a, d["id"], "withdraw")


async def test_follow_intent(a, allow, now):
    async with Atlas(authorize=allow, clock=lambda: now[0]) as s:
        assert "question" in await s.chat(a, "c", "提醒评审 REV-1")
        d = await s.chat(a, "c", "明天上午9点")
        assert d["rule"]["kind"] == "review"
        await s.confirm(a, "c", d["id"], d["signature"])
        await s.observe(a, "REV-1", 2, "returned")
        with pytest.raises(Stale):
            await s.observe(a, "REV-1", 1, "approved")
        now[0] = d["rule"]["due"]
        assert await s.pulse(a) == 1
