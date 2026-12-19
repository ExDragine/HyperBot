"""Delegate through the Harness tool without sharing the parent toolset."""

import asyncio

from _common import access, allow, verify
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel

from hyperbot import Atlas, Member


async def parent(messages, info):
    last = messages[-1].parts[-1]
    if isinstance(last, ToolReturnPart):
        assert "42" in str(last.content)
        return ModelResponse(parts=[TextPart(str(6 * 7))])
    return ModelResponse(
        parts=[ToolCallPart("delegate_task", {"agent_name": "check", "task": "Compute 6 times 7"})]
    )


async def check(messages, info):
    return ModelResponse(parts=[TextPart(str(sum([7] * 6)))])


async def main():
    members = {"check": Member(FunctionModel(check), "Verify arithmetic independently.")}
    async with Atlas(authorize=allow, model=FunctionModel(parent), verifier=verify, members=members) as agent:
        await agent.submit(access, "job", "Verify arithmetic")
        task = await agent.drain(access)
        assert task.result == "42" and task.history[0]["member"] == "check", task
        print(task.history)


asyncio.run(main())
