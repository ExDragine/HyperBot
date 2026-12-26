"""Pydantic AI calls outside the conversational harness."""

from typing import Any

from pydantic_ai import Agent, UsageLimits
from pydantic_ai import messages as pai
from pydantic_ai.capabilities import AbstractCapability, RetryOnModelErrors
from pydantic_ai.models.wrapper import WrapperModel

from utils.agent_context import AgentContext
from utils.configs import EnvConfig
from utils.harness_profiles import repetition_guard, tool_budgets
from utils.llm_factory import create_agent_model, structured_output_options
from utils.structured_llm import structured_output

from .pydantic_messages import _content, _feedback, _project
from .pydantic_tools import (
    AuxiliaryToolState,
    LocalFunctionToolset,
    LocalToolPolicy,
    charge_tool_attempt,
    read_failure_reporter,
    tool_succeeded,
)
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
            result = await charge_tool_attempt(ctx, handler, args)
            success = tool_succeeded(result)
            return result
        finally:
            record_harness_tool(success)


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
        output, suffix = structured_output(schema, options, allow_prose=allow_prose)
        instructions += suffix
    context = context or AgentContext()
    prompt = TurnMessage(role="user", content=content)
    state = AuxiliaryToolState(state={"messages": [prompt]})
    functions = LocalFunctionToolset(tools or (), state)
    toolsets = [functions] if functions.tools else []
    attempt_limit = EnvConfig.AGENT_MODEL_ATTEMPT_LIMIT or EnvConfig.AGENT_MODEL_CALL_LIMIT
    attempts = ModelAttempts(attempt_limit if toolsets else min(max_attempts, attempt_limit))
    controls = [_Usage(attempts), *(capabilities or ())]
    if max_attempts > 1:
        controls.append(RetryOnModelErrors(max_attempts=max_attempts))
    if toolsets:
        controls.extend((LocalToolPolicy(state), repetition_guard(), read_failure_reporter(state)))
        controls.extend(tool_budgets())
    agent = Agent(
        _AuxiliaryProvider(model, component, attempts), instructions=instructions, output_type=output, deps_type=AgentContext,
        capabilities=controls, toolsets=toolsets, retries=0,
    )
    # A classifier must not silently make a second decision after invalid output.
    limits = UsageLimits(
        request_limit=EnvConfig.AGENT_MODEL_CALL_LIMIT if toolsets else 1,
        tool_calls_limit=EnvConfig.AGENT_TOOL_CALL_LIMIT if toolsets else None,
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
