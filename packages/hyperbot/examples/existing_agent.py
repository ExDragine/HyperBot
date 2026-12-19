"""Keep an existing agent and channel under host control."""

import asyncio

from _common import access, allow, channel, read, reviewer, rule, verify

from hyperbot import Atlas, HyperBot, ResearchSupervisor


class ExistingAgent:
    async def run(self, prompt, context):
        return str(6 * 7)


async def main():
    agent = ExistingAgent()

    async def execute(request):
        return await agent.run(request["objective"], request["context"])

    async with HyperBot(
        authorize=allow,
        agent=Atlas(executor=execute, verifier=verify),
        supervisor=ResearchSupervisor(readers={"value": read}, reviewer=reviewer),
    ) as bot:
        result = await bot.run(
            access=access, request_id="task", objective="Compute the result", evidence=[rule]
        )
        if result.delivery == "ready":
            result = await bot.commit(access, result, channel)
        print(result.delivery)


asyncio.run(main())
