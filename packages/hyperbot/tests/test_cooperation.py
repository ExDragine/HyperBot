import asyncio

import pytest
from pydantic_ai.exceptions import ModelTimeoutError

from hyperbot import Denied, ProjectTeam, Receipt, Role, SQLiteStore, Stale
from hyperbot.atlas.cooperation import Finding, Paused, Verdict


async def setup(team, a):
    for name in ("A", "B", "复核"):
        await team.assign(a, "demo", Role(name=name, brief="task " + name))
    return team.cooperation(a, "demo")


async def test_shared_board_followup_rework_delivery(a, allow):
    async with ProjectTeam(authorize=allow) as team:
        session = await setup(team, a)
        barrier = asyncio.Barrier(2)
        reviews = []

        async def answer(p, schema):
            if schema is Verdict:
                assert p["name"] == "复核"
                assert "补查完成" in p["board"]
                reviews.append(p)
                return Verdict(approved=len(reviews) > 1, report="再算" if len(reviews) == 1 else "验收通过")
            if p["task"] == "再算":
                assert "FAIL" in p["board"]
                return Finding(evidence="已重算", followup="")
            if p["task"] == "补查":
                assert p["name"] == "B"
                return Finding(evidence="补查完成", followup="补查")
            assert set(p["active"].values()) == {"A", "B"}
            assert p["check_conflicts"] == (p["name"] == "A")
            await asyncio.wait_for(barrier.wait(), 2)
            return Finding(evidence=p["name"], followup="补查" if p["name"] == "A" else "")

        discussion, run = await session.run("数据", answer)
        assert run["calls"] == 6 and run["final"] == "验收通过"
        assert not (await team.projects(a))["demo"]["history"]
        with pytest.raises(Denied):
            await team.commit(a, discussion, receipt=Receipt(key="test", confirmed=False))
        assert (await session.run(None, None))[0] == discussion
        await team.commit(a, discussion, receipt=Receipt(key="test", confirmed=True))
        assert "cooperation" not in (await team.projects(a))["demo"]


@pytest.mark.parametrize("action", ["cancel", "disable", "revoke"])
async def test_fences_late_results(a, action):
    permitted = True
    async with ProjectTeam(authorize=lambda *_: permitted) as team:
        session = await setup(team, a)
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow(*_):
            started.set()
            await release.wait()
            return Finding(evidence="late", followup="")

        task = asyncio.create_task(session.run("demo", slow))
        await asyncio.wait_for(started.wait(), 2)
        with pytest.raises(Paused):
            await session.run(None, slow)
        if action == "cancel":
            assert await session.cancel()
        elif action == "disable":
            await team.configure(a, "demo", "A", enabled=False)
        else:
            permitted = False
        release.set()
        with pytest.raises((Stale, Denied)):
            await task
        permitted = True
        assert not (await team.projects(a))["demo"]["history"]


async def test_reopen_after_crash_and_expiry(a, allow, now, tmp_path):
    async def crash(*_):
        raise RuntimeError("offline")

    async with SQLiteStore(tmp_path) as store:
        session = await setup(ProjectTeam(storage=store, authorize=allow, clock=lambda: now[0]), a)
        with pytest.raises(RuntimeError):
            await session.run("demo", crash)
    now[0] += 50
    async with SQLiteStore(tmp_path) as store:
        team = ProjectTeam(storage=store, authorize=allow, clock=lambda: now[0])
        _, run = await team.cooperation(a, "demo").run(None, good)
        assert run["calls"] == 5


async def good(p, schema):
    if schema is Verdict:
        return Verdict(approved=True, report="done")
    return Finding(evidence=p["name"], followup="")


@pytest.mark.parametrize("mode", ["review", "budget", "timeout"])
async def test_limits(a, allow, mode):
    async with ProjectTeam(authorize=allow) as team:
        session = await setup(team, a)

        async def loop(p, schema):
            if mode == "timeout":
                raise TimeoutError
            if schema is Verdict:
                return Verdict(approved=False, report="retry")
            return Finding(evidence="x", followup=p["task"] + "!" if mode == "budget" else "")

        with pytest.raises(Paused):
            await session.run("demo", loop)
        run = (await team.projects(a))["demo"]["cooperation"]
        assert "final" not in run
        assert run["calls"] == {"review": 7, "budget": 10, "timeout": 6}[mode]


async def test_timeout_transfers_work_without_forging_authorship(a, allow):
    async with ProjectTeam(authorize=allow) as team:
        session = await setup(team, a)

        async def complete(packet, schema):
            if packet["name"] == "A":
                raise ModelTimeoutError("test", "timed out")
            return await good(packet, schema)

        discussion, run = await session.run("demo", complete)
        assert run["calls"] == 4
        assert run["jobs"][0]["owner"] == "B"
        assert "接管" in discussion.notes["A"]
        assert discussion.notes["复核"] == "done"


async def test_preferred_peer_cannot_choose_reviewer(a, allow):
    async with ProjectTeam(authorize=allow) as team:
        session = await setup(team, a)
        await team.assign(a, "demo", Role(name="C", brief="task C"))

        async def choose(packet, schema):
            if packet["task"] == "task A":
                return Finding(evidence="a", followup="check", preferred="C")
            if packet["task"] == "check":
                assert packet["name"] == "C"
                return Finding(evidence="b", followup="verify", preferred="复核")
            return await good(packet, schema)

        _, run = await session.run("demo", choose)
        assert run["jobs"][3]["owner"] == "C"
        assert run["jobs"][4]["owner"] in {"A", "B"}
        assert run["jobs"][5]["owner"] == "复核"
