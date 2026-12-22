"""Pydantic AI calls outside the conversational harness."""

import json
from typing import Any

from pydantic_ai import Agent, NativeOutput, PromptedOutput, TextOutput, ToolOutput, UsageLimits
from pydantic_ai import messages as pai
from pydantic_ai.capabilities import AbstractCapability, RetryOnModelErrors
from pydantic_ai.exceptions import ToolFailedError, ToolRetryError
from pydantic_ai.models.wrapper import WrapperModel
from pydantic_ai.usage import RunUsage

from utils.agent_context import AgentContext
from utils.configs import EnvConfig
from utils.harness_profiles import repetition_guard
from utils.llm_factory import create_agent_model, structured_output_options
from utils.structured_llm import parse_json_response
from utils.tool_registry import ToolSpec

from .pydantic_messages import _content, _feedback, _project
from .pydantic_tools import AuxiliaryToolState, LocalToolPolicy, native_tool, tool_succeeded
from .transcript import TurnMessage
from .usage import ModelAttempts, native_model_call, record_harness_tool


def _estimate_item(item):
    match item:
        case pai.BinaryContent():
            return {"type": "file"}
        case pai.TextContent(content=text):
            return text
        case _:
            return item


def _estimate_parts(messages, instructions):
    """Classify SDK parts without serializing binary payloads into token estimates."""
    if instructions:
        yield {"role": "system", "content": instructions}
    for message in messages:
        for part in message.parts:
            if isinstance(part, pai.SystemPromptPart):
                yield {"role": "system", "content": part.content}
            elif isinstance(part, pai.ToolCallPart):
                yield {"role": "assistant", "tool_calls": [{"name": part.tool_name, "args": part.args}]}
            elif isinstance(part, (pai.TextPart, pai.ThinkingPart)):
                yield {"role": "assistant", "content": part.content}
            elif isinstance(part, (pai.UserPromptPart, pai.ToolReturnPart, pai.RetryFeedbackPart)):
                items = part.content if isinstance(part.content, (list, tuple)) else [part.content]
                yield {
                    "role": "tool" if isinstance(part, pai.ToolReturnPart) else "user",
                    "content": [_estimate_item(item) for item in items],
                }


class _AuxiliaryProvider(WrapperModel):
    """Measure the actual provider invocation, inside the SDK retry loop."""

    def __init__(self, model, component, attempts):
        super().__init__(model)
        self.component = component
        self.attempts = attempts

    async def request(self, messages, model_settings, model_request_parameters):
        params = model_request_parameters
        instructions = (
            [part.content for part in params.instruction_parts] if params.instruction_parts is not None
            else next((m.instructions for m in reversed(messages) if isinstance(m, pai.ModelRequest) and m.instructions), None)
        )
        with native_model_call(
            self.component, self.model_name, _estimate_parts(messages, instructions),
            [*params.function_tools, *params.output_tools], retry=self.attempts.start(),
        ) as finish:
            response = await super().request(messages, model_settings, params)
            finish(response.usage)
            return response


class _Usage(AbstractCapability):
    def __init__(self, attempts):
        self.attempts = attempts

    async def prepare_model_request(self, ctx, request_context):
        self.attempts.step = ctx.run_step
        return request_context

    async def wrap_tool_execute(self, ctx, *, call, tool_def, args, handler):
        success = False
        try:
            result = await handler(args)
            success = tool_succeeded(result)
            return result
        except (ToolFailedError, ToolRetryError):
            # The SDK only charges a tool after a successful return.
            ctx.usage.incr(RunUsage(tool_calls=1))
            raise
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
    kwargs: dict[str, Any], instructions, content, *, schema=None, method=None, component="assistant",
    allow_prose=False, tools=None, capabilities=None, context: AgentContext | None = None, return_result=False,
):
    max_attempts = 1 + kwargs.get("max_retries", 0)
    model_options = kwargs.copy()
    model_options["max_retries"] = 0
    model = create_agent_model(**model_options)
    output = str
    if schema is not None:
        options = structured_output_options(kwargs["model"], kwargs.get("provider"), method=method)
        output = _output(schema, options, allow_prose=allow_prose)
        if options["method"] == "text_json":
            instructions += "\nReturn only valid JSON matching this schema:\n" + json.dumps(
                schema.model_json_schema(), ensure_ascii=False,
            )
    context = context or AgentContext()
    prompt = TurnMessage(role="user", content=content)
    state = AuxiliaryToolState(state={"messages": [prompt]})
    functions = [
        native_tool(item, state) if isinstance(item, ToolSpec) else item
        for item in tools or ()
    ]
    attempt_limit = EnvConfig.AGENT_MODEL_ATTEMPT_LIMIT or EnvConfig.AGENT_MODEL_CALL_LIMIT
    attempts = ModelAttempts(attempt_limit if functions else min(max_attempts, attempt_limit))
    controls = [_Usage(attempts), *(capabilities or ())]
    if max_attempts > 1:
        controls.append(RetryOnModelErrors(max_attempts=max_attempts))
    if functions:
        controls.extend((LocalToolPolicy(state), repetition_guard()))
    agent = Agent(
        _AuxiliaryProvider(model, component, attempts), instructions=instructions, output_type=output, deps_type=AgentContext,
        capabilities=controls, tools=functions, retries=0,
    )
    # A classifier must not silently make a second decision after invalid output.
    limits = UsageLimits(
        request_limit=EnvConfig.AGENT_MODEL_CALL_LIMIT if functions else 1,
        tool_calls_limit=EnvConfig.AGENT_TOOL_CALL_LIMIT if functions else None,
    )
    result = await agent.run(_content(prompt), deps=context, usage_limits=limits)
    if not return_result:
        return result.output
    messages = [TurnMessage(role="user", content=content)]
    for msg in result.all_messages():
        if isinstance(msg, pai.ModelResponse):
            messages.append(_project(msg, model.system))
        else:
            for part in msg.parts:
                if isinstance(part, pai.ToolReturnPart):
                    messages.extend(_feedback(part))
    return {"messages": messages, **({"structured_response": result.output} if schema else {})}
