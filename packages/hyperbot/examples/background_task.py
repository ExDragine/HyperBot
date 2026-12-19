import asyncio
from tempfile import TemporaryDirectory

from _common import access, allow, verify

from hyperbot import Atlas, SQLiteStore


def planner(task):
    if not task["steps"]:
        return dict(kind="plan", steps=["Ask for input"])
    if not task["answers"]:
        return dict(kind="ask", questions=[dict(id="value", question="Which value?")])
    if not task["notes"]:
        return dict(kind="advance", note=task["answers"]["value"])
    return dict(kind="finish", result=task["notes"][0])


async def main(path):
    def agent(db):
        return Atlas(storage=db, authorize=allow, planner=planner, verifier=verify)

    async with SQLiteStore(path) as db:
        jobs = agent(db)
        await jobs.submit(access, "job", "Get the value")
        print((await jobs.drain(access)).questions)
    async with SQLiteStore(path) as db:
        jobs = agent(db)
        await jobs.answer(access, "job", {"value": "42"})
        print((await jobs.drain(access)).result)


with TemporaryDirectory() as path:
    asyncio.run(main(path))
