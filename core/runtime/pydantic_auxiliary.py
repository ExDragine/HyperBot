"""Pydantic AI calls outside the conversational harness."""

from typing import Any

from pydantic_ai import Agent, UsageLimits
from pydantic_ai import messages as pai
from pydantic_ai.capabilities import AbstractCapability, RetryOnModelErrors

from core.contracts.agent_context import AgentContext
from core.contracts.transcript import TurnMessage
from core.decision.structured_llm import structured_output
from core.infrastructure.configs import current_config
from core.providers.llm_factory import create_agent_model, structured_output_options
from core.runtime.harness_profiles import repetition_guard, tool_budgets

from .pydantic_messages import _content, _feedback, _project
from .pydantic_tools import (
    AuxiliaryToolState,
    LocalFunctionToolset,
    LocalToolPolicy,
    charge_tool_attempt,
    read_failure_reporter,
    tool_succeeded,
)
from .usage import MeteredModel, ModelAttempts, record_harness_tool


class _Usage(AbstractCapability):
    def __init__(self, component, attempts):
        self.component = component
        self.attempts = attempts

    def get_wrapper_model(self, model):
        return MeteredModel(model, self.component, self.attempts)

    async def before_model_request(self, ctx, request_context):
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
    snapshot = current_config()
    attempt_limit = snapshot.AGENT_MODEL_ATTEMPT_LIMIT or snapshot.AGENT_MODEL_CALL_LIMIT
    attempts = ModelAttempts(attempt_limit if toolsets else min(max_attempts, attempt_limit))
    controls = [_Usage(component, attempts), *(capabilities or ())]
    if max_attempts > 1:
        controls.append(RetryOnModelErrors(max_attempts=max_attempts))
    if toolsets:
        controls.extend((LocalToolPolicy(state), repetition_guard(), read_failure_reporter(state)))
        controls.extend(tool_budgets())
    agent = Agent(
        model, instructions=instructions, output_type=output, deps_type=AgentContext,
        capabilities=controls, toolsets=toolsets, retries=0,
    )
    # A classifier must not silently make a second decision after invalid output.
    limits = UsageLimits(
        request_limit=snapshot.AGENT_MODEL_CALL_LIMIT if toolsets else 1,
        tool_calls_limit=snapshot.AGENT_TOOL_CALL_LIMIT if toolsets else None,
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
