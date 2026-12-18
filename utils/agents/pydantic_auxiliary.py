"""Pydantic AI calls outside the conversational harness."""

import json
from types import SimpleNamespace

from pydantic_ai import Agent, NativeOutput, PromptedOutput, TextOutput, ToolOutput, UsageLimits
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import ModelResponse, ToolReturnPart

from utils.agent_context import FrontierRuntimeContext
from utils.configs import EnvConfig
from utils.harness_profiles import repetition_guard
from utils.llm_factory import create_agent_model, structured_output_options
from utils.structured_llm import parse_json_response
from utils.tool_registry import ToolSpec

from .pydantic_messages import _content, _feedback, _project, usage_metadata
from .pydantic_tools import LocalResult, native_tool
from .transcript import TurnMessage
from .usage import native_model_call, record_harness_tool


class _Usage(AbstractCapability):
    def __init__(self, component):
        self.component = component

    async def wrap_model_request(self, ctx, *, request_context, handler):
        params = request_context.model_request_parameters
        messages = [
            {"role": "assistant" if isinstance(msg, ModelResponse) else "user", "content": part.content}
            for msg in request_context.messages
            for part in msg.parts if isinstance(getattr(part, "content", None), str)
        ]
        view = SimpleNamespace(messages=messages, system_message=None, tools=[*params.function_tools, *params.output_tools])
        with native_model_call(self.component, request_context.model.model_name, view) as finish:
            response = await handler(request_context)
            finish(usage_metadata(response.usage))
            return response

    async def wrap_tool_execute(self, ctx, *, call, tool_def, args, handler):
        success = False
        try:
            result = await handler(args)
            receipt = getattr(result, "metadata", None)
            success = not isinstance(receipt, LocalResult) or receipt.message.status != "error"
            return result
        finally:
            record_harness_tool(success)


def _output(schema, options, *, allow_prose):
    if options["method"] == "json_schema":
        return NativeOutput(schema, strict=options.get("strict"))
    if options["method"] == "function_calling":
        return ToolOutput(schema)
    if options["method"] == "json_mode":
        return PromptedOutput(schema)
    if options["method"] != "text_json":
        raise ValueError("Unknown structured output method")

    def validate(text: str):
        if allow_prose and len(text) <= 150_000:
            start, end = text.find("{"), text.rfind("}")
            if 0 <= start < end:
                text = text[start:end + 1]
        return parse_json_response(schema, text)

    # Some thinking models reject both forced tools and JSON response_format.
    return TextOutput(validate)


async def run_auxiliary(
    kwargs, instructions, content, *, schema=None, method=None, component="assistant",
    allow_prose=False, tools=None, capabilities=None, config=None, return_result=False,
):
    model = create_agent_model(**kwargs)
    output = str
    if schema is not None:
        options = structured_output_options(kwargs["model"], kwargs.get("provider"), model, method=method)
        output = _output(schema, options, allow_prose=allow_prose)
        if options["method"] == "text_json":
            instructions += "\nReturn only valid JSON matching this schema:\n" + json.dumps(
                schema.model_json_schema(), ensure_ascii=False,
            )
    config = config or {}
    identity = config.get("configurable", {})
    context = FrontierRuntimeContext(
        user_id=str(identity.get("user_id", "")), group_id=identity.get("group_id"),
        group_member_role=identity.get("group_member_role"), workspace_dir=identity.get("workspace_dir", ""),
    )
    state = SimpleNamespace(config=config, state={"messages": []}, read_only_tools=frozenset())
    functions = [
        native_tool(item, state) if isinstance(item, ToolSpec) or hasattr(item, "coroutine") else item
        for item in tools or ()
    ]
    controls = [_Usage(component), *(capabilities or ())]
    if functions:
        controls.append(repetition_guard())
    agent = Agent(
        model, instructions=instructions, output_type=output, deps_type=FrontierRuntimeContext,
        capabilities=controls, tools=functions, retries=0,
    )
    # A classifier must not silently make a second decision after invalid output.
    limits = UsageLimits(
        request_limit=EnvConfig.AGENT_MODEL_CALL_LIMIT if functions else 1,
        tool_calls_limit=EnvConfig.AGENT_TOOL_CALL_LIMIT if functions else None,
    )
    result = await agent.run(_content(SimpleNamespace(content=content)), deps=context, usage_limits=limits)
    if not return_result:
        return result.output
    messages = [TurnMessage(type="human", content=content)]
    for msg in result.all_messages():
        if isinstance(msg, ModelResponse):
            messages.append(_project(msg, model.system))
        else:
            for part in msg.parts:
                if isinstance(part, ToolReturnPart):
                    messages.extend(_feedback(part))
    return {"messages": messages, **({"structured_response": result.output} if schema else {})}
