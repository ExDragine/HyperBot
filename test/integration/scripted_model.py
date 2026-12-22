"""Offline Pydantic AI models for exercising the real Harness in subprocesses."""

from pydantic_ai import messages as pai
from pydantic_ai.models.function import FunctionModel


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

    return FunctionModel(respond, model_name="contract-model")


async def exercise(model, tools, *, prompt="test", context=None, config=None, policies=None, memory=None):
    from utils.agent_context import AgentContext
    from utils.agents.pydantic_runtime import run_pydantic
    from utils.agents.workspace import prepare_workspace

    if context is None:
        root, memory = prepare_workspace("sandbox", "test")
        context = AgentContext("test", None, None, root)
    return await run_pydantic(
        model=model, tools=tools, skill_tools=[], system_prompt="stable prefix",
        middleware=policies or [], state={"messages": [{"role": "user", "content": prompt}]},
        context=context, config=config or {}, document=None, memory_dir=memory,
        profile="qq", allow_local_tools=True, reporter=None,
    )


def images(parts):
    return [
        item for part in parts if isinstance(part, (pai.UserPromptPart, pai.ToolReturnPart))
        and isinstance(part.content, list) for item in part.content
        if isinstance(item, pai.BinaryContent) and item.media_type.startswith("image/")
    ]
