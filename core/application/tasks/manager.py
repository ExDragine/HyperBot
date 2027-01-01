"""Clockwork use cases, independent of SQL, QQ and the scheduler implementation."""
import asyncio
import json
import logging
import time
import uuid
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import replace
from typing import Any

from core.contracts.tasks import Execution, Schedule, Task, TaskMetadata, TaskRepository, TaskRunResult

from . import state as rules

logger = logging.getLogger(__name__)


class ScheduleRejected(RuntimeError):
    """A timer rejected the change. The repository transaction must roll back."""


class TaskManager:
    def __init__(self, store: TaskRepository, schedule: Schedule, can_reach_group, *, clock=time.time,
                 windows: dict[str, rules.OneShotWindow] | None = None):
        self._windows = dict(windows or {})
        self.store = store
        self.schedule = schedule
        self._can_reach_group = can_reach_group
        self._clock = clock
        self._job_func = None
        self._writes = asyncio.Lock()

    def set_job_func(self, func):
        self._job_func = func

    async def run_task_now(self, job_id: str) -> TaskRunResult:
        if self._job_func is None:
            raise RuntimeError("No task executor bound")
        return await self._job_func(job_id)

    async def restore(self):
        for task, groups, meta in await self.store.details():
            if rules.agent_task(task) and not rules.matches_target(meta, groups):
                logger.warning("任务 %s 目标不一致，拒绝恢复", task.job_id)
                continue
            try:
                self.schedule.install(task)
            except Exception:
                logger.exception("无法恢复任务 %s，继续恢复其他任务", task.job_id)
                try:
                    self.schedule.remove(task.job_id)
                except Exception:
                    logger.exception("清理未成功恢复的任务 %s 失败", task.job_id)

    @asynccontextmanager
    async def _change(self, job_id: str):
        """A rejected schedule rolls back the edit. A failed commit restores the old job."""
        async with self._writes:
            touched = False
            previous = None
            try:
                async with self.store.edit(job_id) as state:
                    previous = deepcopy(state.task)
                    archived = bool(state.metadata and state.metadata.archived)
                    yield state
                    task = state.task
                    if task == previous and archived == bool(state.metadata and state.metadata.archived):
                        return
                    touched = True
                    try:
                        if not task or (state.metadata and state.metadata.archived):
                            self.schedule.remove(job_id)
                        else:
                            self.schedule.install(task)
                    except Exception as error:
                        raise ScheduleRejected(job_id) from error
            except BaseException:
                if touched:
                    try:
                        if previous is None or archived:
                            self.schedule.remove(job_id)
                        else:
                            self.schedule.install(previous)
                    except Exception:
                        logger.exception("无法恢复原任务 %s，需核对调度状态", job_id)
                raise

    async def register_task(
        self,
        job_id: str,
        name: str,
        handler_module: str,
        handler_function: str,
        trigger_type: str,
        trigger_args: dict,
        group_ids: list[int],
        description: str | None = None,
        enabled: bool = True,
        misfire_grace_time: int = 60,
        metadata: TaskMetadata | dict[str, Any] | None = None,
        bot_user_id: str | None = None,
    ) -> Task:
        async with self._change(job_id) as state:
            groups = sorted(set(group_ids))
            if state.task is not None:
                if rules.agent_task(state.task) or handler_module == rules.AGENT_MODULE:
                    raise FileExistsError(f"自动任务 ID 已存在: {job_id}")
                if rules.active(state, self._clock()):
                    raise RuntimeError("任务执行中")
                task = state.task
                if (task.trigger_type, json.loads(task.trigger_args), task.handler_module,
                    task.handler_function, state.groups) != (
                    trigger_type, trigger_args, handler_module, handler_function, groups
                ):
                    state.task = replace(task, trigger_type=trigger_type, trigger_args=json.dumps(trigger_args),
                                         handler_module=handler_module, handler_function=handler_function,
                                         updated_at=int(self._clock()))
                    state.groups = groups
                return state.task

            task = Task(job_id=job_id, name=name, description=description, handler_module=handler_module,
                        handler_function=handler_function, trigger_type=trigger_type,
                        trigger_args=json.dumps(trigger_args), enabled=enabled, misfire_grace_time=misfire_grace_time)
            if rules.agent_task(task) and not (bot_user_id and str(bot_user_id).strip()):
                raise ValueError("自动任务必须绑定机器人账号")
            state.task, state.groups = task, groups
            if metadata:
                state.metadata = (TaskMetadata(job_id=job_id, **metadata) if isinstance(metadata, dict)
                                  else replace(metadata, job_id=job_id))
            if bot_user_id is not None:
                state.account = str(bot_user_id)
            return task

    async def register_scheduled_task(
        self,
        *,
        job_id: str,
        name: str,
        prompt: str,
        trigger_type: str,
        trigger_args: dict,
        owner_user_id: str,
        target_type: str,
        target_id: str | int,
        bot_user_id: str,
        description: str | None = None,
        enabled: bool = True,
        misfire_grace_time: int = 300,
        created_from: str = "tool",
        delivery_mode: str = "final",
    ) -> Task:
        """注册统一的用户自动任务。"""
        if target_type not in {"group", "user"} or not str(target_id).isascii() or not str(target_id).isdigit() or int(target_id) <= 0:
            raise ValueError("自动任务目标必须是有效的群号或用户号")
        target_id = str(int(target_id))
        group_ids = [int(target_id)] if target_type == "group" else []
        return await self.register_task(
            job_id=job_id,
            name=name,
            handler_module=rules.AGENT_MODULE,
            handler_function=rules.AGENT_FUNCTION,
            trigger_type=trigger_type,
            trigger_args=trigger_args,
            group_ids=group_ids,
            description=description,
            enabled=enabled,
            misfire_grace_time=misfire_grace_time,
            bot_user_id=bot_user_id,
            metadata=TaskMetadata(
                job_id=job_id,
                owner_user_id=str(owner_user_id),
                target_type=target_type,
                target_id=str(target_id),
                prompt=prompt,
                created_from=created_from,
                delivery_mode=delivery_mode,
            ),
        )

    async def update_task_trigger(self, job_id, trigger_type, trigger_args):
        if job_id in self._windows:
            return False
        try:
            async with self._change(job_id) as state:
                if not state.task or rules.active(state, self._clock()):
                    return False
                state.task = replace(state.task, trigger_type=trigger_type, trigger_args=json.dumps(trigger_args),
                                     updated_at=int(self._clock()))
                return True
        except ScheduleRejected:
            logger.exception("调度器拒绝修改任务 %s", job_id)
            return False

    async def update_task_groups(self, job_id, group_ids):
        if job_id in self._windows:
            return False
        groups = sorted(set(group_ids))
        if any(group <= 0 for group in groups):
            return False
        account = await self.store.account(job_id)
        if account and not await self._can_reach_group(account, groups):
            return False
        async with self.store.edit(job_id) as state:
            if not state.task or rules.active(state, self._clock()):
                return False
            now = int(self._clock())
            if rules.agent_task(state.task):
                meta = state.metadata
                if (not account or account != state.account or not meta or meta.archived
                        or meta.target_type != "group" or len(groups) != 1):
                    return False
                state.metadata = replace(meta, target_id=str(groups[0]), updated_at=now)
            state.groups = groups
            state.task.updated_at = now
            return True

    async def _enable(self, job_id, enabled):
        try:
            async with self._change(job_id) as state:
                window = self._windows.get(job_id)
                if enabled and window and self._clock() >= window.start:
                    return False
                if not state.task or (enabled and state.metadata and state.metadata.archived):
                    return False
                state.task = replace(state.task, enabled=enabled, updated_at=int(self._clock()))
                return True
        except ScheduleRejected:
            logger.exception("调度器拒绝修改任务 %s", job_id)
            return False

    async def enable_task(self, job_id):
        return await self._enable(job_id, True)

    async def disable_task(self, job_id):
        return await self._enable(job_id, False)

    async def delete_task(self, job_id):
        try:
            async with self._change(job_id) as state:
                if not state.task or rules.active(state, self._clock()):
                    return False
                state.task = state.metadata = state.account = state.lease = None
                state.groups = []
                return True
        except ScheduleRejected:
            logger.exception("调度器拒绝修改任务 %s", job_id)
            return False

    async def archive_task(self, job_id):
        try:
            async with self._change(job_id) as state:
                if not state.task or rules.active(state, self._clock()):
                    return False
                rules.archive(state, int(self._clock()))
                return True
        except ScheduleRejected:
            logger.exception("调度器拒绝修改任务 %s", job_id)
            return False

    async def claim_execution(self, job_id, timeout):
        async with self.store.edit(job_id) as state:
            return rules.claim(state, uuid.uuid4().hex, timeout, self._clock(), self._windows.get(job_id))

    async def begin_agent_delivery(self, job_id, token, target_type, target_id):
        async with self.store.edit(job_id) as state:
            rules.begin_delivery(state, token, target_type, target_id, self._clock())

    async def log_execution(
        self,
        job_id: str,
        status: str,
        execution_time: int,
        duration_ms: int | None = None,
        error_message: str | None = None,
        error_traceback: str | None = None,
        output_summary: str | None = None,
        groups_sent: list[int] | None = None,
        messages_sent: int = 0,
        scheduled_time: int | None = None,
        claim_token: str | None = None,
    ) -> str:
        record = Execution(
            job_id=job_id, status=status, execution_time=execution_time, duration_ms=duration_ms,
            error_message=error_message, error_traceback=error_traceback, output_summary=output_summary,
            groups_sent=json.dumps(groups_sent) if groups_sent else None, messages_sent=messages_sent,
            scheduled_time=scheduled_time,
        )
        async with self._writes:
            try:
                next_run = self.schedule.next_run(job_id)
            except Exception:
                logger.exception("无法获取任务 %s 的下次执行时间", job_id)
                next_run = None
            async with self.store.edit(job_id) as state:
                remove = rules.settle(state, record, claim_token, next_run, int(self._clock()))
            if remove:
                try:
                    self.schedule.remove(job_id)
                except Exception:
                    logger.exception("已停用任务 %s，清理调度失败", job_id)
        return record.status

    async def list_tasks(self, enabled=None, keyword=None, owner_user_id=None, include_archived=False):
        rows = await self.store.details(enabled=enabled, keyword=keyword, owner_user_id=owner_user_id,
                                        include_archived=include_archived)
        return [task for task, _, _ in rows]

    async def list_task_details(self, *, enabled=None, keyword=None, include_archived=False, job_id=None):
        return await self.store.details(enabled=enabled, keyword=keyword, include_archived=include_archived, job_id=job_id)

    async def get_task(self, job_id):
        rows = await self.store.details(job_id=job_id, include_archived=True)
        return rows[0][0] if rows else None

    async def get_task_groups(self, job_id):
        rows = await self.store.details(job_id=job_id, include_archived=True)
        return rows[0][1] if rows else []

    async def get_task_metadata(self, job_id):
        return (await self.store.metadata([job_id])).get(job_id)

    async def get_task_metadata_map(self, job_ids=None):
        return await self.store.metadata(job_ids)

    async def user_can_manage_task(self, job_id: str, user_id: str, is_superuser: bool = False) -> bool:
        """检查用户是否可以管理指定任务。"""
        if is_superuser:
            return await self.get_task(job_id) is not None
        metadata = await self.get_task_metadata(job_id)
        return bool(metadata and metadata.owner_user_id == str(user_id))

    async def get_execution_history(self, job_id=None, limit=50, status=None):
        return await self.store.history(job_id, limit, status)

    async def get_task_statistics(self, job_id):
        task = await self.get_task(job_id)
        if not task:
            return {}
        recent_history = await self.get_execution_history(job_id, 10)
        return {
            "job_id": task.job_id,
            "name": task.name,
            "enabled": task.enabled,
            "total_runs": task.total_runs,
            "success_runs": task.success_runs,
            "failed_runs": task.failed_runs,
            "success_rate": task.success_runs / task.total_runs if task.total_runs > 0 else 0,
            "last_run_time": task.last_run_time,
            "next_run_time": task.next_run_time,
            "recent_history": [
                {
                    "execution_time": h.execution_time,
                    "status": h.status,
                    "duration_ms": h.duration_ms,
                    "output_summary": h.output_summary,
                }
                for h in recent_history
            ],
        }
