"""Bind Python tool functions to Pydantic AI."""

import inspect
import json
from dataclasses import dataclass, field
from functools import lru_cache, partial
from typing import Any, Never, Protocol, get_type_hints

import anyio
from pydantic import ValidationError
from pydantic_ai import ModelRetry, RunContext, Tool, ToolFailed, ToolReturn
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.exceptions import ToolFailedError, ToolRetryError
from pydantic_ai.toolsets import FunctionToolset, ToolsetTool
from pydantic_ai.usage import RunUsage

from core.capabilities.tool_registry import LocalQuery, ToolFailure, ToolResult, ToolSpec
from core.contracts.agent_context import AgentContext
from core.contracts.tools import HOST_TOOLS, host_tool
from core.contracts.transcript import TurnMessage

from .tool_errors import EndTurn as EndTurn
from .tool_errors import ReadFailure, invoke_tool
from .usage import record_harness_tool

_INJECTED = frozenset({"context", "state", "tool_call_id", "workspace"})


class ToolExecutionState(Protocol):
    state: dict[str, Any]
    failure_hints: dict[tuple[str, str], str]
    read_only_tools: frozenset[str]


@dataclass(slots=True)
class AuxiliaryToolState:
    state: dict[str, Any]
    failure_hints: dict[tuple[str, str], str] = field(default_factory=dict)
    read_only_tools: frozenset[str] = frozenset()


class LocalToolPolicy[StateT: ToolExecutionState](AbstractCapability[AgentContext]):
    def __init__(self, turn: StateT):
        self.turn = turn

    async def on_tool_validate_error(self, ctx, *, call, tool_def, args, error):
        if not isinstance(error, ValidationError) or not (tool_def.metadata or {}).get("hyperbot_local"):
            raise error
        # A validation failure never reaches wrap_tool_execute. Charge it exactly once.
        ctx.usage.incr(RunUsage(tool_calls=1))
        record_harness_tool(False)
        properties = tool_def.parameters_json_schema.get("properties", {})
        fields = sorted({str(e["loc"][0]) for e in error.errors(include_input=False)
                         if e["loc"] and e["loc"][0] in properties})
        hint = "工具参数不合法，请按工具定义核对参数。" + ("请检查 " + "、".join(fields) if fields else "")
        reject_tool(self.turn, ctx, call.tool_name, hint, correctable=True)


@lru_cache(maxsize=512)
def _contract(function):
    """Expose only business parameters and the SDK's RunContext to native Tool validation."""
    hints = get_type_hints(function, include_extras=True)
    params = inspect.signature(function).parameters
    injected = _INJECTED.intersection(params)
    public = [inspect.Parameter("ctx", inspect.Parameter.POSITIONAL_ONLY, annotation=RunContext[AgentContext])]
    public.extend(p.replace(annotation=hints.get(name, Any)) for name, p in params.items() if name not in injected)
    return inspect.Signature(public), injected


@dataclass(frozen=True, slots=True)
class LocalResult:
    """Only our own tool receipts may populate the delivery transcript."""

    message: TurnMessage


def tool_succeeded(result: object) -> bool:
    if isinstance(result, ToolReturn) and isinstance(result.metadata, LocalResult):
        return result.metadata.message.status != "error"
    return True


def local_result(ctx, name, content, *, artifact=None):
    # The message projector consumes LocalResult, so import its shared encoder lazily.
    from .pydantic_messages import _content

    if not isinstance(content, (str, list)):
        content = json.dumps(content, ensure_ascii=False, default=str)
    message = TurnMessage(
        role="tool", content=content, name=name, tool_call_id=ctx.tool_call_id, artifact=artifact,
    )
    return ToolReturn(_content(message), metadata=LocalResult(message))


def reject_tool(turn, ctx, name, reason, *, correctable=False) -> Never:
    turn.failure_hints[name, ctx.tool_call_id] = reason
    if correctable and not ctx.last_attempt:
        raise ModelRetry(reason)
    raise ToolFailed(reason)


async def _run_local(turn: ToolExecutionState, ctx, name, arguments, call, *, text_only: bool):
    """Apply the same failure, retry and receipt policy after SDK validation."""
    async def operation():
        relay = host_tool.get()
        if relay is not None and name in HOST_TOOLS:
            value = await relay(name, arguments, ctx.tool_call_id, ctx.deps)
        else:
            value = await call()
        artifact = None
        if text_only and not isinstance(value, str):
            raise TypeError("Local queries must return text")
        if isinstance(value, ToolResult):
            value, artifact = value
        elif isinstance(value, tuple):
            raise TypeError("Tools returning artifacts must return ToolResult")
        if isinstance(value, ToolFailure):
            if value.cause is not None:
                raise value.cause
            reject_tool(turn, ctx, name, str(value))
        return local_result(ctx, name, value, artifact=artifact)

    return await invoke_tool(ctx, name, arguments, operation, read_only=name in turn.read_only_tools)


def native_tool(impl, turn):
    return bind_local_tool(impl, turn) if isinstance(impl, ToolSpec) else impl


class LocalFunctionToolset(FunctionToolset[AgentContext]):
    """Bind one authorized snapshot. Foreign SDK tools keep their own return semantics."""

    def __init__(self, items, turn: ToolExecutionState, *, id: str | None = None):
        super().__init__([native_tool(item, turn) for item in items], id=id)
        self.turn = turn

    async def call_tool(
        self, name: str, tool_args: dict[str, Any], ctx: RunContext[AgentContext], tool: ToolsetTool[AgentContext],
    ) -> Any:
        if not isinstance(self.tools.get(name), LocalQuery):
            return await super().call_tool(name, tool_args, ctx, tool)
        call = partial(super().call_tool, name, tool_args, ctx, tool)
        return await _run_local(self.turn, ctx, name, tool_args, call, text_only=True)


async def charge_tool_attempt(ctx, handler, args):
    """The SDK charges successful calls. Account for failed and retried executions once."""
    try:
        return await handler(args)
    except (ToolFailedError, ToolRetryError):
        ctx.usage.incr(RunUsage(tool_calls=1))
        raise


def read_failure_reporter(turn):
    from pydantic_ai_harness import ReportToolErrors

    def format_error(ctx, info):
        reason = str(info.error)
        turn.failure_hints[info.name, info.tool_call_id] = reason
        return reason

    return ReportToolErrors(exceptions=(ReadFailure,), format_error=format_error)


def bind_local_tool(impl: ToolSpec, turn: ToolExecutionState) -> Tool:
    """Keep signature adaptation confined to legacy declarations with injected arguments."""
    function = impl.function
    signature, injected = _contract(function)
    name = impl.name

    async def execute(ctx: RunContext[AgentContext], /, **kwargs):
        supplied = {"context": ctx.deps, "state": turn.state, "tool_call_id": ctx.tool_call_id}
        if "workspace" in injected:
            supplied["workspace"] = getattr(ctx, "workspace", None)
        arguments = kwargs | {key: supplied[key] for key in injected}

        async def call():
            if inspect.iscoroutinefunction(function):
                return await function(**arguments)
            return await anyio.to_thread.run_sync(partial(function, **arguments))

        return await _run_local(turn, ctx, name, kwargs, call, text_only=False)

    execute.__name__ = name
    execute.__doc__ = function.__doc__
    execute.__dict__["__signature__"] = signature
    execute.__annotations__ = {key: p.annotation for key, p in signature.parameters.items()}
    return Tool(
        execute, name=name, takes_ctx=True, sequential=True, max_retries=2, metadata={"hyperbot_local": True},
    )
