import asyncio

import pytest

from hyperbot import Atlas, Attention, Bulletin, Denied, Routine, Routines, Signal, SQLiteStore, Stale


async def activate(jobs, a, **kwargs):
    item = await jobs.propose(a, Routine(goal="test", **kwargs))
    await jobs.manage(a, item["id"], "confirm", signature=item["signature"])
    return item["id"]


async def test_watch_baseline_change_review_and_quiet(a, allow, now, tmp_path):
    async with Routines(storage=SQLiteStore(tmp_path), authorize=allow, clock=lambda: now[0]) as jobs:
        key = await activate(jobs, a, kind="watch", source="feed")
        calls = []

        async def report(p):
            calls.append(p)
            return Bulletin(notify=True, summary="result", quote="new")

        for n, text in enumerate(["old", "old", "new"]):
            assert await jobs.tick(a, read=lambda _, value=text: value, analyze=report, verify=allow) == (
                n == 2
            )
            now[0] += 3600
        assert len(calls) == 1 and calls[0]["previous"] == "old"
        await jobs.storage.close()
    async with SQLiteStore(tmp_path) as store:
        jobs = Routines(storage=store, authorize=allow, clock=lambda: now[0])
        bot = Atlas(storage=store, authorize=allow, clock=lambda: now[0])
        (msg,) = await bot.messages(a)
        assert msg["task"] == key and "new" in msg["body"]
        policy = Attention(start=0, end=0)
        await jobs.configure(a, policy, snooze=60)
        assert not jobs.deliverable(a.owner, await store.apply("tasks", a.owner), msg)
        now[0] += 61
        assert jobs.deliverable(a.owner, await store.apply("tasks", a.owner), msg)
        await jobs.manage(a, key, "pause")
        await jobs.manage(a, key, "resume")
        assert not jobs.deliverable(a.owner, await store.apply("tasks", a.owner), msg)


async def test_event_filtered_deduplicated_and_rechecked(a, allow, now):
    async with Routines(authorize=allow, clock=lambda: now[0]) as jobs:
        key = await activate(jobs, a, kind="event", source="quake", minimum=6.0, contains="日本")
        for i, (text, value, n) in enumerate([("日本", 5, 0), ("other", 7, 0), ("日本", 7, 1)]):
            event = Signal(id=str(i), topic="quake", text=text, value=value)
            assert await jobs.publish(a, event) == n
            assert await jobs.publish(a, event) == 0
        entered = asyncio.Event()
        release = asyncio.Event()

        async def analyze(p):
            entered.set()
            await release.wait()
            return Bulletin(notify=True, summary="yes", quote="日本")

        task = asyncio.create_task(jobs.tick(a, analyze=analyze, verify=allow))
        await asyncio.wait_for(entered.wait(), 2)
        assert await jobs.tick(a, analyze=analyze, verify=allow) is None
        await jobs.manage(a, key, "pause")
        release.set()
        with pytest.raises(Stale):
            await task
        assert "messages" not in await jobs.storage.apply("tasks", a.owner)


async def test_no_unapproved_actions_or_unverified_notices(a, allow, now):
    async with Routines(authorize=allow, clock=lambda: now[0]) as jobs:
        row = await jobs.propose(a, Routine(kind="interval", goal="x"))
        assert await jobs.tick(a, analyze=allow, verify=allow) is None
        with pytest.raises(Stale):
            await jobs.manage(a, row["id"], "confirm", signature="stale")
        await jobs.manage(a, row["id"], "confirm", signature=row["signature"])
        for _ in range(3):
            with pytest.raises(Denied):
                await jobs.tick(
                    a, analyze=lambda _: Bulletin(notify=True, summary="fake"), verify=lambda _: False
                )
            now[0] += 3600
        assert (await jobs.list(a))[0]["status"] == "paused"
        assert "messages" not in await jobs.storage.apply("tasks", a.owner)


def test_attention_overnight():
    p = Attention(offset=0)
    assert not p.permits(23 * 3600, None, 0, 0)
    assert not p.permits(7 * 3600, None, 0, 0)
    assert p.permits(8 * 3600, None, 0, 0)
    assert not p.permits(8 * 3600, 8 * 3600 - 10, 0, 0)
    assert not p.permits(8 * 3600, None, 5, 0)


async def test_shared_inbox_enforces_quiet_hours_and_counts_once(a, allow, now):
    from hyperbot import Receipt

    sent = []

    class Channel:
        async def send(self, body, key):
            sent.append(body)
            return Receipt(key=key, confirmed=True)

    async with SQLiteStore() as store:
        jobs = Routines(storage=store, authorize=allow, clock=lambda: now[0])
        agent = Atlas(storage=store, authorize=allow, clock=lambda: now[0], inbox=Channel())
        await jobs.configure(a, Attention(start=0, end=0, daily=1), snooze=100)
        await activate(jobs, a, kind="interval", interval=900)

        async def make_notice():
            await jobs.tick(a, analyze=lambda _: Bulletin(notify=True, summary="hello"), verify=allow)

        await make_notice()
        assert not await agent.flush(a)
        now[0] += 101
        assert await agent.flush(a)
        now[0] += 901
        await make_notice()
        assert not await agent.flush(a)
        assert sent == ["hello"]
