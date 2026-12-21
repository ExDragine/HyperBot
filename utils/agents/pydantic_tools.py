"""Bind Python tool functions to Pydantic AI."""

import inspect
import json
from dataclasses import dataclass
from functools import lru_cache, partial
from typing import Any, Never, get_type_hints

import anyio
from pydantic import ConfigDict, ValidationError, create_model
from pydantic_ai import ModelRetry, RunContext, Tool, ToolFailed, ToolReturn

from utils.agent_context import AgentContext
from utils.tool_registry import ToolContext, ToolFailure, ToolSpec

from .tool_errors import EndTurn as EndTurn
from .tool_errors import invoke_tool
from .transcript import TurnMessage

_INJECTED = frozenset({"config", "runtime", "state"})


@lru_cache(maxsize=512)
def _contract(function):
    hints = get_type_hints(function, include_extras=True)
    fields: dict[str, Any] = {}
    injected = set()
    for name, parameter in inspect.signature(function).parameters.items():
        if name in _INJECTED:
            injected.add(name)
            continue
        default = ... if parameter.default is inspect.Parameter.empty else parameter.default
        fields[name] = (hints.get(name, Any), default)
    schema = create_model(function.__name__, __config__=ConfigDict(extra="forbid"), **fields)
    return schema, injected


@dataclass(frozen=True, slots=True)
class LocalResult:
    """Only our own tool receipts may populate the delivery transcript."""

    message: TurnMessage


def local_result(ctx, name, content, *, artifact=None):
    if not isinstance(content, (str, list)):
        content = json.dumps(content, ensure_ascii=False, default=str)
    message = TurnMessage(
        type="tool", content=content, name=name, tool_call_id=ctx.tool_call_id, artifact=artifact,
    )
    return ToolReturn(message.text, metadata=LocalResult(message))


def reject_tool(turn, ctx, name, reason, *, correctable=False) -> Never:
    turn.failure_hints[name, ctx.tool_call_id] = reason
    if correctable and not ctx.last_attempt:
        raise ModelRetry(reason)
    raise ToolFailed(reason)


async def _invoke(function, arguments) -> Any:
    if inspect.iscoroutinefunction(function):
        return await function(**arguments)
    return await anyio.to_thread.run_sync(partial(function, **arguments))


def native_tool(impl, turn) -> Tool:
    if isinstance(impl, Tool):
        return impl
    return _python_tool(impl, turn)


def _python_tool(impl: ToolSpec, turn) -> Tool:
    function = impl.function
    schema, injected = _contract(function)
    name = impl.name

    async def execute(ctx: RunContext[AgentContext], /, **kwargs):
        try:
            parsed = schema.model_validate({k: v for k, v in kwargs.items() if k not in injected})
        except ValidationError as exc:
            # Never include input values, extra field names or validator exception text.
            fields = sorted({str(e["loc"][0]) for e in exc.errors(include_input=False)
                             if e["loc"] and e["loc"][0] in schema.model_fields})
            hint = "工具参数不合法，请按工具定义核对参数。" + ("请检查 " + "、".join(fields) if fields else "")
            reject_tool(turn, ctx, name, hint, correctable=True)
        supplied = {
            "config": turn.config, "state": turn.state,
            "runtime": ToolContext(ctx.deps, turn.config, turn.state, ctx.tool_call_id or name),
        }
        arguments = {key: getattr(parsed, key) for key in schema.model_fields}
        arguments.update({key: supplied[key] for key in injected})

        async def operation():
            value = await _invoke(function, arguments)
            artifact = None
            if impl.response_format == "content_and_artifact":
                if not isinstance(value, tuple) or len(value) != 2:
                    raise ValueError("Missing tool artifact pair")
                value, artifact = value
            if isinstance(value, ToolFailure):
                if value.cause is not None:
                    raise value.cause
                reject_tool(turn, ctx, name, str(value))
            return local_result(ctx, name, value, artifact=artifact)

        return await invoke_tool(ctx, name, kwargs, operation, read_only=name in turn.read_only_tools)

    bound = Tool.from_schema(
        execute, name, impl.description, schema.model_json_schema(), takes_ctx=True, sequential=True,
    )
    bound.max_retries = 2
    return bound
