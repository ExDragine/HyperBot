"""Retry only transient read failures. Keep model feedback free of raw exceptions."""

import asyncio
import logging
import math
from dataclasses import replace
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx2
from pydantic_ai import ModelRetry, ToolFailed
from pydantic_ai.exceptions import ApprovalRequired, CallDeferred, RunCancelled, SkipToolExecution, UsageLimitExceeded
from pydantic_ai.usage import RunUsage
from pydantic_ai_harness.detect_loops import LoopDetectedError

from utils.milky_errors import is_milky_transport_error, milky_error_details

logger = logging.getLogger(__name__)


class AgentBudgetExceeded(RuntimeError):
    """The active runtime refused another model or tool call."""


BUDGET_ERRORS = (AgentBudgetExceeded,)
WEB_SEARCH_TOOL_NAMES = frozenset({
    "deepseek_web_search", "deepseek_web_fetch",
    "web_search_exa", "web_fetch_exa", "tavily_search", "tavily_extract",
    "tavily_map", "tavily_crawl", "tavily_research",
})


class ToolExecutionUncertainError(RuntimeError):
    """A potentially mutating tool failed; do not invite the model to repeat it."""


class ReadFailure(Exception):
    """A sanitized failure for Harness ReportToolErrors."""


class EndTurn(Exception):
    """Stop immediately, including unexecuted siblings in a tool batch."""


_CONTROL_FLOW = (
    EndTurn, *BUDGET_ERRORS, LoopDetectedError, ToolExecutionUncertainError, ModelRetry, ToolFailed,
    ApprovalRequired, CallDeferred, RunCancelled, SkipToolExecution, UsageLimitExceeded,
)
_BACKOFF = (0.5, 1.0)
_MAX_WAIT = 5.0


def _status(exc):
    return getattr(getattr(exc, "response", None), "status_code", None) or getattr(exc, "status_code", None)


def _limited(exc):
    if (status := _status(exc)) is not None:
        return status == 429
    return any(
        marker in str(exc).lower() for marker in ("429", "rate limit", "too many requests", "usage limit", "quota")
    )


def read_only_error_message(exc: Exception) -> str:
    if isinstance(exc, PermissionError) or _status(exc) in (401, 403):
        return "工具访问被拒绝。不得绕过权限或重复尝试该操作。"
    if _limited(exc):
        return "查询服务已限流。停止继续搜索或切换后端，使用已有证据完成回复，并说明资料可能不完整。"
    if isinstance(exc, (ValueError, FileNotFoundError)) or _status(exc) in (400, 404, 422):
        return "查询参数无效或目标不存在。请检查参数或使用其他已有证据，不要编造结果。"
    return "查询工具暂时不可用。可使用其他已授权工具或已有证据继续，说明未能完成的查询。"


def _retry_after(exc) -> float | None:
    headers = getattr(getattr(exc, "response", None), "headers", None) or {}
    raw = headers.get("retry-after", headers.get("Retry-After", getattr(exc, "retry_after", None)))
    if raw is None:
        return None
    try:
        seconds = float(raw)
    except (TypeError, ValueError, OverflowError):
        try:
            seconds = max(0.0, (parsedate_to_datetime(str(raw)) - datetime.now(UTC)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return math.inf
    return seconds if math.isfinite(seconds) and seconds >= 0 else math.inf


def retry_delay(exc: Exception, attempt: int) -> float | None:
    """Never shorten Retry-After. Stop on unknown limits or waits too long for chat."""
    if attempt >= len(_BACKOFF) or isinstance(exc, PermissionError):
        return None
    status = _status(exc)
    if status is not None and status not in (408, 429) and not (type(status) is int and 500 <= status < 600):
        return None
    wait = _retry_after(exc)
    if _limited(exc):
        if status != 429 or wait is None:
            return None
    elif status is None and not (
        isinstance(exc, (TimeoutError, ConnectionError, httpx2.NetworkError, httpx2.TimeoutException,
                         httpx2.RemoteProtocolError))
        or is_milky_transport_error(exc)
    ):
        return None
    delay = max(wait or 0, _BACKOFF[attempt])
    return delay if delay <= _MAX_WAIT else None


def _has_slot(ctx):
    # Pydantic AI 2.83 keeps in-flight calls out of RunUsage until completion.
    # Isolate the SDK's reservation accessor here until it has a public export.
    from pydantic_ai._usage_reservations import reserved_tool_calls

    limits = getattr(ctx, "usage_limits", None)
    if not limits or limits.tool_calls_limit is None:
        return True
    # Project one retry on top of the in-flight batch. Do not mutate shared usage to check it.
    calls = ctx.usage.tool_calls + max(1, reserved_tool_calls(ctx.usage)) + 1
    try:
        limits.check_before_tool_call(replace(ctx.usage, tool_calls=calls))
    except UsageLimitExceeded:
        return False
    return True



async def _retry(ctx, name, attempt, delay):
    from .group_turn import group_run
    from .private_turn import private_run
    from .usage import record_harness_tool

    if not _has_slot(ctx):
        return False
    logger.info("Retrying read tool name=%s retry=%d wait=%.2f", name, attempt + 1, delay)
    await asyncio.sleep(delay)
    if not _has_slot(ctx):
        return False
    # The SDK accounts for the final success. Intermediate failures are invisible to it.
    ctx.usage.incr(RunUsage(tool_calls=1))
    scoped = private_run.get() if getattr(ctx.deps, "group_id", None) is None else group_run.get()
    if scoped and (harness := scoped.harness):
        await harness.charge("tools", harness.host.tool_limit, category="read_retry")
    record_harness_tool(False)
    return True


async def invoke_tool(ctx, name, arguments, operation, *, read_only):
    """One logical tool call. Retry only the I/O, never the agent, approvals or delivery."""
    attempt = 0
    while True:
        try:
            return await operation()
        except _CONTROL_FLOW:
            raise
        except Exception as exc:
            delay = retry_delay(exc, attempt) if read_only else None
            if delay is not None and await _retry(ctx, name, attempt, delay):
                attempt += 1
                continue
            logger.warning(
                "Tool failed name=%s error_type=%s attempts=%d%s", name, type(exc).__name__, attempt + 1,
                milky_error_details(exc, sensitive=arguments),
            )
            if read_only:
                raise ReadFailure(read_only_error_message(exc)) from None
            raise ToolExecutionUncertainError(name) from None
