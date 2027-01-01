"""Offline Pydantic AI models for exercising the real Harness in subprocesses."""

from decimal import Decimal

from pydantic_ai import messages as pai
from pydantic_ai.models.function import FunctionModel


class OfflineModel(FunctionModel):
    """Synthetic calls are free unless a billing test supplies a cost."""

    async def request(self, *args, **kwargs):
        response = await super().request(*args, **kwargs)
        if response.usage.cost is None and not response.usage.unmeasured_requests:
            response.usage.cost = Decimal(0)
        return response


def answer(content="", *, tool_calls=()):
    parts = [pai.TextPart(content)] if content else []
    parts.extend(pai.ToolCallPart(call["name"], call["args"], call["id"]) for call in tool_calls)
    return pai.ModelResponse(parts=parts)


def scripted_model(responses, *, observe=None):
    replies = iter(responses)

    async def respond(messages, info):
        if observe:
            names = {tool.name for tool in info.function_tools}
            names.update(tool.kind for tool in info.model_request_parameters.native_tools)
            parts = [part for message in messages for part in message.parts]
            if info.instructions:
                parts.insert(0, pai.SystemPromptPart(info.instructions))
            observe(names, parts)
        reply = next(replies, None)
        if reply is None:
            raise AssertionError("Unexpected extra model call")
        return reply(messages, info) if callable(reply) else reply

    return OfflineModel(respond, model_name="contract-model")


async def exercise(model, tools, *, prompt="test", context=None, policies=None, memory=None, document=None):
    from core.contracts.agent_context import AgentContext
    from core.runtime.pydantic_runtime import run_pydantic
    from core.runtime.workspace import prepare_workspace

    if context is None:
        root, memory = prepare_workspace("sandbox", "test")
        context = AgentContext("test", None, None, root)
    return await run_pydantic(
        model=model, tools=tools, skill_tools=[], system_prompt="stable prefix",
        middleware=policies or [], state={"messages": [{"role": "user", "content": prompt}]},
        context=context, document=document, memory_dir=memory,
        profile="qq", allow_local_tools=True, reporter=None,
    )


def images(parts):
    return [
        item for part in parts if isinstance(part, (pai.UserPromptPart, pai.ToolReturnPart))
        and isinstance(part.content, list) for item in part.content
        if isinstance(item, pai.BinaryContent) and item.media_type.startswith("image/")
    ]
