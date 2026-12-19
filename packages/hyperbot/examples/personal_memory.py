import asyncio

from _common import access, allow

from hyperbot import ContinuousLearning


async def main():
    async with ContinuousLearning(authorize=allow) as learning:
        await learning.remember(access, dict(topic="reports", value="Start with dates", terms=["report"]))
        print(await learning.recall(access, "Write a report"))
        await learning.forget(access, "reports")


asyncio.run(main())
