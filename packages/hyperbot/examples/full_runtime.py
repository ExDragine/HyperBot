"""Offline Pydantic AI main, verification, evidence review and delivery."""

import asyncio
import json

from _common import access, allow, channel, read, reviewer, rule, verify
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from hyperbot import HyperBot


async def calculate(messages, info):
    return ModelResponse(parts=[TextPart(str(6 * 7))])


async def judge(messages, info):
    packet = json.loads(messages[-1].parts[-1].content)
    verdict = reviewer(packet) if "phase" in packet else {"passed": verify(packet)}
    return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, verdict)])


async def extract(messages, info):
    # This arithmetic request contains no durable preference.
    return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"signals": []})])


async def main():
    async with HyperBot.from_models(
        authorize=allow,
        model=FunctionModel(calculate),
        review_model=FunctionModel(judge),
        learning_model=FunctionModel(extract),
        readers={"value": read},
        delivery=channel,
    ) as bot:
        await bot.learning.configure(access, auto=True)
        result = await bot.run(
            access=access, request_id="count", objective="Compute and check 6 times 7", evidence=[rule]
        )
        assert result.delivery == "delivered" and result.usage["repairs"] == 1, result
        await bot.learning.collect(access)
        print(result.usage)


asyncio.run(main())
