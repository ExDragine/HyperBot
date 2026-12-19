"""Exercise a real Harness turn with a local Pydantic AI model."""

import asyncio

from _common import access, allow, verify
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel

from hyperbot import Atlas


async def calculate(messages, info):
    return ModelResponse(parts=[TextPart(str(6 * 7))])


async def main():
    async with Atlas(authorize=allow, model=FunctionModel(calculate), verifier=verify) as agent:
        await agent.submit(access, "demo", "Calculate 6 times 7")
        task = await agent.drain(access, "demo")
        print(task.result)
        assert task.result == "42"


asyncio.run(main())
