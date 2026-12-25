"""Scheduled execution outcomes, separate from persistence and registration."""

import asyncio
import importlib
import time
import traceback

from utils.agents.runtime import agent_timeout
from utils.configs import EnvConfig

from .task_models import TaskRunResult


class TaskExecutor:
    """任务执行器 - 包装原始任务函数，添加监控和群组管理"""

    def __init__(self, task_manager):
        self.task_manager = task_manager

    async def execute(self, job_id: str) -> TaskRunResult:
        """Manual and scheduled invocations share the same durable claim and outcome."""
        start = time.monotonic()
        execution_time = int(time.time())
        manager = self.task_manager
        claimed = manager.claim_execution(job_id, EnvConfig.AGENT_JOB_TIMEOUT_SECONDS)
        if isinstance(claimed, TaskRunResult):
            if claimed.status in {"skipped", "failed"}:
                await manager.log_execution(job_id, claimed.status, execution_time, error_message=claimed.reason)
            return claimed

        task, metadata, token, account = claimed
        error = trace = None
        try:
            handler = self._load_handler(task.handler_module, task.handler_function)
            if manager.is_agent_task(task):
                async with agent_timeout(EnvConfig.AGENT_JOB_TIMEOUT_SECONDS):
                    result = await handler(
                        job_id=job_id, claim_token=token, bot_user_id=account, manager=manager, metadata=metadata,
                    )
            else:
                result = await handler(job_id=job_id)
            if not isinstance(result, TaskRunResult):
                result = TaskRunResult(status="unknown", reason="处理器未返回执行结果，请核对发送记录")
        except asyncio.CancelledError:
            await manager.log_execution(job_id, "cancelled", execution_time, claim_token=token)
            raise
        except Exception as exc:
            error = str(exc)
            trace = traceback.format_exc()
            result = TaskRunResult(status="timeout" if isinstance(exc, TimeoutError) else "failed")
            manager.logger.error(f"任务 {job_id} 执行失败: {error}\n{trace}")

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

    def _load_handler(self, module_name: str, function_name: str):
        """动态加载任务处理函数"""
        module = importlib.import_module(module_name)
        return getattr(module, function_name)
