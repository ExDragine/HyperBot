"""Progress events for Harness execution."""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

logger = logging.getLogger(__name__)


@dataclass
class ProgressEvent:
    """Agent 执行过程中的用户可读进度事件。"""

    type: Literal[
        "thinking",
        "tool_call_start",
        "tool_call",
        "tool_result",
        "subagent_start",
        "subagent_done",
        "assistant_preamble",
        "text_delta",
        "done",
    ]
    message: str
    detail: dict[str, Any] | None = None


ProgressReporter = Callable[[ProgressEvent], Awaitable[None]]


async def emit_progress(reporter: ProgressReporter | None, event: ProgressEvent) -> None:
    """安全调用 reporter，reporter 自身异常不中断 Agent 执行。"""
    if reporter is None:
        return
    try:
        await reporter(event)
    except Exception as exc:
        logger.warning("Progress reporter 调用失败: %s", type(exc).__name__)
