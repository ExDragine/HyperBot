import asyncio

from _common import access, allow

from hyperbot import Atlas


async def main():
    async with Atlas(authorize=allow) as agent:
        d = await agent.preview(
            access, "demo", dict(kind="review", label="Changes requested", target="REV-1", due=0)
        )
        await agent.confirm(access, "demo", d["id"], d["signature"])
        await agent.observe(access, "REV-1", version=1, status="returned")
        await agent.pulse(access)
        print(await agent.messages(access))


asyncio.run(main())
