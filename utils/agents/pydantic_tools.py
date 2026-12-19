"""Bind Python tool functions to Pydantic AI."""

import inspect
import json
from dataclasses import dataclass
from functools import lru_cache, partial
from typing import Any, get_type_hints

import anyio
from pydantic import ConfigDict, ValidationError, create_model
from pydantic_ai import RunContext, Tool, ToolFailed, ToolReturn
from pydantic_ai_harness.detect_loops import LoopDetectedError

from utils.agent_context import AgentContext
from utils.tool_registry import ToolContext, ToolSpec

from .tool_errors import BUDGET_ERRORS, ToolExecutionUncertainError, tool_failure
from .transcript import TurnMessage

_INJECTED = frozenset({"config", "runtime", "state"})


class PrivateReadFailure(Exception):
    """Only sanitized, conclusive read failures may be reported by ReportToolErrors."""


class EndTurn(Exception):
    """Stop immediately, including unexecuted siblings in a tool batch."""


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


def local_result(ctx, name, content, *, artifact=None, failed=False):
    if not isinstance(content, (str, list)):
        content = json.dumps(content, ensure_ascii=False, default=str)
    message = TurnMessage(
        type="tool", content=content, name=name, tool_call_id=ctx.tool_call_id, artifact=artifact,
        status="error" if failed else "success",
    )
    return ToolReturn(message.text, metadata=LocalResult(message))


def reject_tool(turn, ctx, name, reason):
    if not getattr(turn, "private_harness", None):
        return local_result(ctx, name, reason, failed=True)
    turn.failure_hints[name, ctx.tool_call_id] = reason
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
        except ValidationError:
            return reject_tool(turn, ctx, name, "工具参数不合法，请按工具定义核对参数。")
        supplied = {
            "config": turn.config, "state": turn.state,
            "runtime": ToolContext(ctx.deps, turn.config, turn.state, ctx.tool_call_id or name),
        }
        arguments = {key: getattr(parsed, key) for key in schema.model_fields}
        arguments.update({key: supplied[key] for key in injected})
        try:
            value = await _invoke(function, arguments)
            artifact = None
            if getattr(impl, "response_format", "") == "content_and_artifact":
                if not isinstance(value, tuple) or len(value) != 2:
                    raise ValueError("Missing tool artifact pair")
                value, artifact = value
            return local_result(ctx, name, value, artifact=artifact)
        except (EndTurn, *BUDGET_ERRORS, LoopDetectedError, ToolExecutionUncertainError):
            raise
        except Exception as exc:
            reason = tool_failure(exc, name, kwargs, read_only=name in turn.read_only_tools)
            if getattr(turn, "private_harness", None):
                # tool_failure raises for writes and unknown operations.
                raise PrivateReadFailure(reason) from None
            return local_result(ctx, name, reason, failed=True)

    return Tool.from_schema(
        execute, name, impl.description, schema.model_json_schema(), takes_ctx=True, sequential=True,
    )
