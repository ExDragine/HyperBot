"""Progress events for Harness execution."""

import logging

from utils.agent_protocol import ProgressEvent, ProgressReporter

__all__ = ["ProgressEvent", "ProgressReporter", "emit_progress"]

logger = logging.getLogger(__name__)


async def emit_progress(reporter: ProgressReporter | None, event: ProgressEvent) -> None:
    """安全调用 reporter，reporter 自身异常不中断 Agent 执行。"""
    if reporter is None:
        return
    try:
        await reporter(event)
    except Exception as exc:
        logger.warning("Progress reporter 调用失败: %s", type(exc).__name__)
