import asyncio

from _common import access, allow, read, rule

from hyperbot import ResearchSupervisor


async def main():
    async with ResearchSupervisor(authorize=allow, readers={"value": read}) as supervisor:
        session = await supervisor.open(
            access, dict(id="goal", text="List the value", requires=["value"]), [rule]
        )
        await session.collect()
        text = await session.summarize()
        verdict, receipt = await session.submit_once(text, "report")
        print(verdict.code, receipt.confirmed, text)


asyncio.run(main())
