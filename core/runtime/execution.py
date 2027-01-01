"""Transport-independent Agent lifetime, deadlines, and outcome contract."""

import asyncio
import inspect
import json
import logging
import time
import uuid
from contextvars import ContextVar
from functools import wraps
from typing import Any, Literal, NotRequired, TypedDict

from pydantic_ai import exceptions as model_errors
from pydantic_ai_harness.detect_loops import LoopDetectedError
from pydantic_ai_harness.spend_limits import UnpricedModelError

from core.concurrency import conversation_workspace_key, normalize_workspace_key, run_serialized
from core.contracts import AgentArtifact
from core.contracts.transcript import reply
from core.infrastructure.configs import config_scope, current_config

from .progress import ProgressEvent, emit_progress
from .tool_errors import BUDGET_ERRORS, ToolExecutionUncertainError, WeeklyQuotaExceeded
from .usage import collect_run_usage, usage_registry

logger = logging.getLogger(__name__)
current_run_id: ContextVar[str | None] = ContextVar("agent_run_id", default=None)
AgentStatus = Literal["success", "failed", "silent", "timeout"]
_TERMINAL_PROGRESS_TIMEOUT_SECONDS = 1.0


class AgentResult(TypedDict):
    response: dict[str, Any]
    total_time: float
    artifacts: list[AgentArtifact]
    should_reply: bool
    status: AgentStatus
    run_id: str
    error: NotRequired[str]
    error_code: NotRequired[str]
    usage: NotRequired[dict[str, Any]]


def failure_code(exc: Exception) -> str | None:
    """Keep public error codes stable without translating native failures into SDK exceptions."""
    if isinstance(exc, UnpricedModelError):
        return "model_unpriced"
    if isinstance(exc, WeeklyQuotaExceeded):
        return "weekly_quota_exceeded"
    if isinstance(exc, BUDGET_ERRORS):
        return "budget_exceeded"
    if isinstance(exc, LoopDetectedError):
        return "repeated_tool_calls"
    if isinstance(exc, ToolExecutionUncertainError):
        return "tool_execution_uncertain"
    if isinstance(exc, TimeoutError):
        return "ModelTimeoutError"
    for kind, code in (
        (model_errors.ModelContextWindowExceededError, "ContextOverflowError"),
        (model_errors.ModelRequestTimeout, "ModelTimeoutError"),
        (model_errors.ModelTimeoutError, "ModelTimeoutError"),
        (model_errors.ModelRateLimitError, "ModelRateLimitError"),
        (model_errors.ModelQuotaExceededError, "ModelRateLimitError"),
        (model_errors.ModelConnectionError, "ModelConnectionError"),
        (model_errors.ModelAuthenticationError, "ModelAuthenticationError"),
        (model_errors.ModelNotFoundError, "ModelNotFoundError"),
        (model_errors.ModelRequestRejectedError, "ModelInvalidRequestError"),
        (model_errors.ModelAPIError, "ModelAPIError"),
    ):
        if isinstance(exc, kind):
            return code
    return None


_ERROR_MESSAGES = {
    "model_unpriced": "无法核算本次模型费用，已停止本轮。请联系管理员检查模型单价或用量回报。",
    "weekly_quota_exceeded": "这周的聊天额度用完啦，周一零点恢复。",
    "budget_exceeded": "本次任务已达到调用上限，已停止继续执行。请缩小任务范围后再试。",
    "repeated_tool_calls": "检测到重复工具调用，已停止本轮。请先核对已完成的操作。",
    "tool_execution_uncertain": "工具执行遇到异常，已停止后续操作。此前操作可能已经生效，请先核实执行结果。",
    "ContextOverflowError": "本次对话内容超出处理上限，请缩短消息或拆分任务后重试。",
    "ModelTimeoutError": "模型请求超时，请稍后重试。",
    "ModelRateLimitError": "服务请求过于频繁，请稍后重试。",
    "ModelConnectionError": "暂时无法连接服务，请稍后重试。",
    "ModelInvalidRequestError": "服务无法处理本次请求，请联系管理员检查请求参数。",
}


def agent_error_message(exc: Exception) -> str:
    """User-facing summaries must not contain provider response payloads."""
    if isinstance(exc, TimeoutError):
        return "本轮处理超时，请稍后重试。"
    code = failure_code(exc)
    if code in {"ModelAuthenticationError", "ModelPermissionDeniedError", "ModelNotFoundError"}:
        return "服务配置或访问权限异常，请联系管理员检查。"
    return _ERROR_MESSAGES.get(code or "", "💥 服务暂时不可用，请稍后重试。")


async def _emit_failure_progress(reporter, event: ProgressEvent) -> None:
    try:
        async with asyncio.timeout(_TERMINAL_PROGRESS_TIMEOUT_SECONDS):
            await emit_progress(reporter, event)
    except TimeoutError:
        logger.debug("Terminal progress notification timed out")


def managed_agent_turn(function):
    """Apply one lifetime boundary around construction, execution and extraction.

    Cancellation propagates to the caller. Failures never rerun the entire turn.
    Doing so could repeat already-completed platform writes.
    """
    signature = inspect.signature(function)

    @wraps(function)
    async def wrapped(*args, **kwargs) -> AgentResult:
        bound = signature.bind(*args, **kwargs)
        owner = bound.arguments.get("self")
        snapshot = getattr(owner, "_config", None)
        with config_scope(snapshot or current_config()) as config:
            return await run_bound(config, bound, *args, **kwargs)

    async def run_bound(config, bound, *args, **kwargs) -> AgentResult:
        bound.apply_defaults()
        values = bound.arguments
        reporter = values.get("progress_reporter")
        scope = normalize_workspace_key(
            values.get("workspace_key_override")
            or conversation_workspace_key(values["user_id"], values.get("group_id"))
        )
        run_id = uuid.uuid4().hex
        token = current_run_id.set(run_id)
        started = time.monotonic()
        with collect_run_usage() as collector:
            result: AgentResult | None = None
            outcome = "cancelled"
            error_code = None
            try:
                result = await run_serialized(
                    f"workspace:{scope}",
                    lambda: function(*args, **kwargs),
                    timeout=config.AGENT_JOB_TIMEOUT_SECONDS,
                )
                if result is None:
                    raise TypeError("Agent turn returned no result")
                result.update(
                    status="failed" if result.get("error") else ("success" if result.get("should_reply", True) else "silent"),
                    run_id=run_id,
                    total_time=time.monotonic() - started,
                )
                outcome = result["status"]
                error_code = result.get("error_code")
                return result
            except asyncio.CancelledError:
                logger.info("Agent cancelled run_id=%s scope=%s", run_id, scope)
                raise
            except Exception as exc:
                code = failure_code(exc)
                status = "timeout" if code == "ModelTimeoutError" else "failed"
                error_code = ("timeout" if isinstance(exc, TimeoutError) else code) or status
                error_name = code if code and isinstance(exc, model_errors.ModelAPIError) else type(exc).__name__
                counts = collector.snapshot()
                logger.error(
                    "Agent failed run_id=%s scope=%s error_type=%s error_code=%s elapsed_s=%.2f "
                    "requests=%s retries=%s tool_calls=%s",
                    run_id, scope, error_name, error_code, time.monotonic() - started,
                    counts["model_requests"], counts["model_retries"], counts["tool_calls"],
                )
                outcome = status
                await _emit_failure_progress(reporter, ProgressEvent(type="done", message=agent_error_message(exc), detail={
                    "success": False, "status": status, "run_id": run_id,
                }))
                result = {
                    "response": {"messages": [reply(agent_error_message(exc))]},
                    "total_time": time.monotonic() - started,
                    "artifacts": [],
                    "should_reply": True,
                    "status": status,
                    "run_id": run_id,
                    "error": error_name,
                    "error_code": error_code,
                }
                return result
            finally:
                usage = collector.snapshot()
                if result is not None:
                    result["usage"] = usage
                usage_registry.record(
                    run_id=run_id, status=outcome, error_code=error_code,
                    duration=time.monotonic() - started, usage=usage,
                )
                logger.info("Agent usage run_id=%s status=%s usage=%s", run_id, outcome, json.dumps(usage))
                current_run_id.reset(token)

    return wrapped
