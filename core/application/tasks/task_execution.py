"""Scheduled execution outcomes, separate from persistence and registration."""

import asyncio
import logging
import time
import traceback
from collections.abc import Callable

from core.concurrency import agent_timeout
from core.contracts.tasks import TaskDispatcher, TaskExecutionStore, TaskRunResult

logger = logging.getLogger(__name__)


class TaskExecutor:
    """任务执行器 - 包装原始任务函数，添加监控和群组管理"""

    def __init__(self, store: TaskExecutionStore, dispatch: TaskDispatcher, timeout: Callable[[], float]):
        self.store = store
        self.dispatch = dispatch
        self.timeout = timeout

    async def execute(self, job_id: str) -> TaskRunResult:
        """Manual and scheduled invocations share the same durable claim and outcome."""
        start = time.monotonic()
        execution_time = int(time.time())
        manager = self.store
        timeout = self.timeout()
        claimed = await manager.claim_execution(job_id, timeout)
        if isinstance(claimed, TaskRunResult):
            if claimed.status in {"skipped", "failed"}:
                await manager.log_execution(job_id, claimed.status, execution_time, error_message=claimed.reason)
            return claimed

        token = claimed.token
        error = trace = None
        try:
            if claimed.is_agent:
                async with agent_timeout(timeout):
                    result = await self.dispatch(claimed)
            else:
                result = await self.dispatch(claimed)
            if not isinstance(result, TaskRunResult):
                result = TaskRunResult(status="unknown", reason="处理器未返回执行结果，请核对发送记录")
        except asyncio.CancelledError:
            await manager.log_execution(job_id, "cancelled", execution_time, claim_token=token)
            raise
        except Exception as exc:
            error = str(exc)
            trace = traceback.format_exc()
            result = TaskRunResult(status="timeout" if isinstance(exc, TimeoutError) else "failed")
            logger.error(f"任务 {job_id} 执行失败: {error}\n{trace}")

        # Never classify a persistence failure as a handler failure and retry settlement.
        recorded_status = await manager.log_execution(
            job_id=job_id,
            status=result.status,
            execution_time=execution_time,
            duration_ms=int((time.monotonic() - start) * 1000),
            error_message=error or result.reason,
            error_traceback=trace,
            output_summary=result.output_summary,
            groups_sent=result.groups_sent,
            messages_sent=result.messages_sent,
            claim_token=token,
        )
        if recorded_status == "unknown":
            result.status = "unknown"
        return result
