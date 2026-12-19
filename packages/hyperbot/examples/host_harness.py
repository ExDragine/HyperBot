"""Attach learning and review to one run of an existing Pydantic AI agent."""

import asyncio

from _common import access, allow, channel, read, reviewer, rule
from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel

from hyperbot import ContinuousLearning, ResearchSupervisor


async def calculate(messages, info):
    return ModelResponse(parts=[TextPart(str(6 * 7))])


async def main():
    host = Agent(FunctionModel(calculate))
    text = "Calculate 6 times 7"
    async with (
        ContinuousLearning(authorize=allow) as learning,
        ResearchSupervisor(authorize=allow, reviewer=reviewer, readers={"value": read}) as supervisor,
    ):
        await learning.remember(access, dict(topic="format", value="Use digits"))
        session = await supervisor.open(access, dict(id="job", text=text, requires=["value"]), [rule])
        caps = await learning.capabilities(access, text, "job")
        result = await host.run(text, capabilities=[*caps, session.output_guardrail()])
        verdict, receipt = await session.submit_once(result.output, "job", channel)
        assert verdict.allowed and receipt.confirmed


asyncio.run(main())
