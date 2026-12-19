import asyncio

import pytest

from hyperbot import Computer, Conflict, Denied, DockerPython, Operation, ProjectTeam, Receipt, Role, Stale


async def test_revoke_read_and_cancel_inflight(a, allow, now):
    async with Computer(authorize=allow, clock=lambda: now[0]) as computer:
        row = await computer.propose(a, Operation(kind="page", payload="https://example.org"))
        args = dict(signature=row["signature"], mode="remember", handler=lambda op: op.payload)
        assert await computer.execute(a, row["id"], **args) == "https://example.org"
        with pytest.raises(Conflict):
            await computer.execute(a, row["id"], **args)
        now[0] += 61

        async def revoke(op):
            await computer.revoke(a, row["id"])
            return "stale"

        with pytest.raises(Stale):
            await computer.execute(a, row["id"], signature=row["signature"], mode="refresh", handler=revoke)


async def test_python_bound_to_exact_operation(a, allow):
    async with Computer(authorize=allow) as computer:
        image = "local/python@sha256:" + "a" * 64
        job = await computer.propose(a, Operation(kind="python", payload="print(123)", runtime=image))

        async def handler(op):
            assert op.runtime == image and op.payload == "print(123)"
            return "123"

        key = job["id"]
        with pytest.raises(Stale):
            await computer.execute(a, key, signature="no", mode="once", handler=handler)
        with pytest.raises(Denied):
            await computer.execute(a, key, signature=job["signature"], mode="remember", handler=handler)

        async def once():
            return await computer.execute(a, key, signature=job["signature"], mode="once", handler=handler)

        first, second = await asyncio.gather(once(), once(), return_exceptions=True)
        assert "123" in (first, second) and any(isinstance(x, Conflict) for x in (first, second))
        args = DockerPython(image).command("test")
        assert {
            "--network=none",
            "--pull=never",
            "--read-only",
            "--cap-drop=ALL",
            "--user=65534:65534",
            image,
        } <= set(args)
        with pytest.raises(ValueError):
            DockerPython("latest")


async def test_team_cross_turn_history_and_stale_commit(a, allow):
    async with ProjectTeam(authorize=allow) as team:
        await team.assign(a, "work", Role(name="a", brief="research"))
        await team.assign(a, "work", Role(name="b", brief="review"))
        reply = await team.consult(
            a, "work", "topic", respond=lambda p: p["name"] + " said " + p["handoff"].get("a", "")
        )
        assert "a said" in reply.notes["b"]
        assert not (await team.projects(a))["work"]["history"]
        await team.commit(a, reply, receipt=Receipt(key="1", confirmed=True))
        reply = await team.consult(a, "work", "again", respond=lambda p: p["history"][0]["topic"])
        assert reply.notes["b"] == "topic"
        await team.remove(a, "work", "a")
        with pytest.raises(Stale):
            await team.commit(a, reply, receipt=Receipt(key="2", confirmed=True))
