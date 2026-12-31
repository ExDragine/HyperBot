import asyncio
import json
import time
import uuid
from contextlib import contextmanager
from typing import Any

from apscheduler.events import EVENT_JOB_MISSED
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from nonebot import logger
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, select

from utils.database import ensure_database_performance_indexes, validate_database_schema
from utils.database.engine import _run_database
from utils.milky_tools import resolve_qq_bot

from . import new_year
from .task_execution import TaskExecutor as TaskExecutor
from .task_models import (
    ScheduledTaskAccount,
    ScheduledTaskMetadata,
    TaskConfig,
    TaskExecutionClaim,
    TaskExecutionHistory,
    TaskGroupMapping,
    TaskRunResult,
)


class TaskManager:
    """定时任务管理器 - 统一管理所有定时任务"""

    AGENT_TASK_HANDLER_MODULE = "plugins.clockwork.agent_task_handler"
    AGENT_TASK_HANDLER_FUNCTION = "run_agent_task"

    JOB_ID_TO_CONFIG_KEY = {
        "apod_everyday": "APOD_GROUP_ID",
        "earth_now": "EARTH_NOW_GROUP_ID",
        "eq_usgs": "EARTHQUAKE_GROUP_ID",
        "daily_news": "NEWS_SUMMARY_GROUP_ID",
        "nrc_merchant_alert": "NRC_MERCHANT_GROUP_ID",
        "happy_new_year": None,
    }

    def __init__(self, scheduler: AsyncIOScheduler, engine: Engine):
        self.scheduler = scheduler
        self.engine = engine
        self.logger = logger
        self._job_func = None

        self.scheduler.add_listener(self._on_job_missed, EVENT_JOB_MISSED)

    def set_job_func(self, func):
        """设置任务执行函数（由 TaskExecutor.execute 提供）"""
        self._job_func = func

    def ensure_schema(self) -> None:
        """检查当前表结构并维护索引；历史 schema 迁移已退役。"""
        validate_database_schema(self.engine, TaskConfig, TaskGroupMapping, TaskExecutionHistory,
                                 ScheduledTaskMetadata, ScheduledTaskAccount, TaskExecutionClaim)
        ensure_database_performance_indexes(self.engine)

    def add_job_to_scheduler(self, task: TaskConfig):
        """将任务添加到 APScheduler"""
        if not self._job_func:
            raise RuntimeError("TaskExecutor 未设置，请先调用 set_job_func()")

        trigger_args = json.loads(task.trigger_args)
        self.scheduler.add_job(
            func=self._job_func,
            trigger=task.trigger_type,
            id=task.job_id,
            args=[task.job_id],
            misfire_grace_time=task.misfire_grace_time,
            replace_existing=True,
            **trigger_args,
        )

        if not task.enabled:
            self.scheduler.pause_job(task.job_id)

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
        metadata: ScheduledTaskMetadata | dict[str, Any] | None = None,
        bot_user_id: str | None = None,
    ) -> TaskConfig:
        """注册新任务到数据库和调度器"""
        with Session(self.engine) as session:
            statement = select(TaskConfig).where(TaskConfig.job_id == job_id)
            existing_task = session.exec(statement).first()

            if existing_task:
                if self.is_agent_task(existing_task) or handler_module == self.AGENT_TASK_HANDLER_MODULE:
                    raise FileExistsError(f"自动任务 ID 已存在: {job_id}")
                return self._update_registered_task(
                    session, existing_task, job_id, trigger_type, trigger_args,
                    handler_module, handler_function, group_ids,
                )

            task = TaskConfig(
                job_id=job_id,
                name=name,
                description=description,
                handler_module=handler_module,
                handler_function=handler_function,
                trigger_type=trigger_type,
                trigger_args=json.dumps(trigger_args),
                enabled=enabled,
                misfire_grace_time=misfire_grace_time,
            )
            if self.is_agent_task(task) and not (bot_user_id and str(bot_user_id).strip()):
                raise ValueError("自动任务必须绑定机器人账号")
            session.add(task)

            for group_id in sorted(set(group_ids)):
                mapping = TaskGroupMapping(
                    job_id=job_id,
                    group_id=group_id,
                )
                session.add(mapping)

            if metadata:
                if isinstance(metadata, ScheduledTaskMetadata):
                    task_metadata = metadata
                    task_metadata.job_id = job_id
                else:
                    task_metadata = ScheduledTaskMetadata(job_id=job_id, **metadata)
                session.add(task_metadata)
            if bot_user_id is not None:
                session.add(ScheduledTaskAccount(job_id=job_id, bot_user_id=str(bot_user_id)))

            self._commit_registration(session, task)
            self._sync_group_config(job_id, group_ids)

            self.logger.info(f"任务 {job_id} 注册成功")
            return task

    def _commit_registration(self, session, task):
        job_id = task.job_id
        # Check all unique keys before touching a scheduler job with the same ID.
        try:
            session.flush()
        except IntegrityError as exc:
            session.rollback()
            if self.is_agent_task(task) and session.exec(select(TaskConfig).filter_by(job_id=job_id)).first():
                raise FileExistsError(f"自动任务 ID 已存在: {job_id}") from exc
            raise
        try:
            self.add_job_to_scheduler(task)
        except Exception:
            session.rollback()
            raise

        try:
            session.commit()
            session.refresh(task)
        except Exception:
            session.rollback()
            try:
                self.scheduler.remove_job(job_id)
            except Exception as cleanup_error:
                self.logger.warning(f"回滚调度器任务 {job_id} 失败: {cleanup_error}")
            raise

    def _update_registered_task(
        self, session, existing_task, job_id, trigger_type, trigger_args,
        handler_module, handler_function, group_ids,
    ) -> TaskConfig:
        updated = False
        new_trigger_args_str = json.dumps(trigger_args, sort_keys=True)
        old_trigger_args_str = json.dumps(
            json.loads(existing_task.trigger_args)
            if isinstance(existing_task.trigger_args, str)
            else existing_task.trigger_args,
            sort_keys=True,
        )

        if existing_task.trigger_type != trigger_type or old_trigger_args_str != new_trigger_args_str:
            self.logger.info(
                f"任务 {job_id} 触发器变更: {existing_task.trigger_type}/{old_trigger_args_str} → {trigger_type}/{new_trigger_args_str}"
            )
            try:
                self.scheduler.reschedule_job(job_id, trigger=trigger_type, **trigger_args)
            except Exception as e:
                self.logger.error(f"更新调度器任务 {job_id} 失败: {e}")
                return existing_task
            existing_task.trigger_type = trigger_type
            existing_task.trigger_args = new_trigger_args_str
            existing_task.updated_at = int(time.time())
            updated = True

        if (
            existing_task.handler_module != handler_module
            or existing_task.handler_function != handler_function
        ):
            existing_task.handler_module = handler_module
            existing_task.handler_function = handler_function
            existing_task.updated_at = int(time.time())
            updated = True

        old_groups = [
            m.group_id
            for m in session.exec(select(TaskGroupMapping).where(TaskGroupMapping.job_id == job_id)).all()
        ]
        new_groups = sorted(set(group_ids))
        if old_groups != new_groups:
            for m in session.exec(select(TaskGroupMapping).where(TaskGroupMapping.job_id == job_id)).all():
                session.delete(m)
            for gid in new_groups:
                session.add(TaskGroupMapping(job_id=job_id, group_id=gid))
            updated = True

        if updated:
            session.add(existing_task)
            session.commit()
            session.refresh(existing_task)
            self._sync_group_config(job_id, group_ids)
            self.logger.info(f"任务 {job_id} 已更新")
        else:
            self.logger.info(f"任务 {job_id} 已存在且配置未变，跳过")
        return existing_task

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
    ) -> TaskConfig:
        """注册统一的用户自动任务。"""
        if target_type not in {"group", "user"} or not str(target_id).isascii() or not str(target_id).isdigit() or int(target_id) <= 0:
            raise ValueError("自动任务目标必须是有效的群号或用户号")
        target_id = str(int(target_id))
        group_ids = [int(target_id)] if target_type == "group" else []
        return await self.register_task(
            job_id=job_id,
            name=name,
            handler_module=self.AGENT_TASK_HANDLER_MODULE,
            handler_function=self.AGENT_TASK_HANDLER_FUNCTION,
            trigger_type=trigger_type,
            trigger_args=trigger_args,
            group_ids=group_ids,
            description=description,
            enabled=enabled,
            misfire_grace_time=misfire_grace_time,
            bot_user_id=bot_user_id,
            metadata=ScheduledTaskMetadata(
                job_id=job_id,
                owner_user_id=str(owner_user_id),
                target_type=target_type,
                target_id=str(target_id),
                prompt=prompt,
                created_from=created_from,
                delivery_mode=delivery_mode,
            ),
        )

    @contextmanager
    def _write_transaction(self):
        # Lock before reading the task and roll back even if the commit itself fails.
        with Session(self.engine, expire_on_commit=False) as session, session.begin():
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            yield session

    async def update_task_trigger(self, job_id: str, trigger_type: str, trigger_args: dict) -> bool:
        """修改任务触发器"""
        if job_id == new_year.JOB_ID:
            return False
        with self._write_transaction() as session:
            if self._active_claim(session, job_id):
                return False
            statement = select(TaskConfig).where(TaskConfig.job_id == job_id)

            task = session.exec(statement).first()
            if not task:
                self.logger.warning(f"任务 {job_id} 不存在")
                return False

            try:
                self.scheduler.reschedule_job(job_id, trigger=trigger_type, **trigger_args)
            except Exception as e:
                self.logger.error(f"更新任务 {job_id} 触发器失败: {e}")
                session.rollback()
                return False

            task.updated_at = int(time.time())
            task.trigger_type = trigger_type
            task.trigger_args = json.dumps(trigger_args)
            session.add(task)

        self.logger.info(f"任务 {job_id} 触发器已更新")
        return True

    @classmethod
    def is_agent_task(cls, task: TaskConfig) -> bool:
        return (task.handler_module, task.handler_function) == (
            cls.AGENT_TASK_HANDLER_MODULE, cls.AGENT_TASK_HANDLER_FUNCTION,
        )

    @staticmethod
    def _matches_target(metadata: ScheduledTaskMetadata | None, groups: list[int]) -> bool:
        if not metadata or not metadata.target_id.isascii() or not metadata.target_id.isdigit():
            return False
        if metadata.target_type == "group":
            return len(groups) == 1 and groups[0] > 0 and str(groups[0]) == metadata.target_id
        return metadata.target_type == "user" and not groups and int(metadata.target_id) > 0

    @staticmethod
    def _active_claim(session, job_id):
        claim = session.get(TaskExecutionClaim, job_id)
        return claim is not None and claim.expires_at > time.time()

    @staticmethod
    def _bound_account(session, job_id: str) -> str | None:
        binding = session.get(ScheduledTaskAccount, job_id)
        return binding.bot_user_id if binding else None

    def _read_account(self, job_id: str) -> str | None:
        with Session(self.engine) as session:
            return self._bound_account(session, job_id)

    @staticmethod
    async def _can_reach_group(account: str, groups: list[int]) -> bool:
        if len(groups) != 1:
            return False
        try:
            available = await resolve_qq_bot(account).get_group_list()
        except Exception as exc:
            logger.warning("无法核对自动任务目标群: {}", type(exc).__name__)
            return False
        return any(str(group.group_id) == str(groups[0]) for group in available)

    async def update_task_groups(self, job_id: str, group_ids: list[int]) -> bool:
        """User tasks have one canonical target. Built-in tasks may fan out."""
        if job_id == new_year.JOB_ID:
            return False  # Its audience follows the live group policy.
        groups = sorted(set(group_ids))
        if any(group_id <= 0 for group_id in groups):
            return False
        # No SQL transaction is held while consulting Milky.
        account = await _run_database(self.engine, self._read_account, job_id)
        if account and not await self._can_reach_group(account, groups):
            return False
        with self._write_transaction() as session:
            task = session.exec(select(TaskConfig).filter_by(job_id=job_id)).first()
            if not task or self._active_claim(session, job_id):
                return False
            now = int(time.time())
            if self.is_agent_task(task):
                if not account or account != self._bound_account(session, job_id):
                    return False
                metadata = session.exec(select(ScheduledTaskMetadata).filter_by(job_id=job_id)).first()
                if not metadata or metadata.archived or metadata.target_type != "group" or len(groups) != 1:
                    return False
                metadata.target_id = str(groups[0])
                metadata.updated_at = now
                session.add(metadata)

            for mapping in session.exec(select(TaskGroupMapping).filter_by(job_id=job_id)).all():
                session.delete(mapping)
            session.add_all(TaskGroupMapping(job_id=job_id, group_id=gid) for gid in groups)
            task.updated_at = now
            session.add(task)

        self._sync_group_config(job_id, groups)
        self.logger.info(f"任务 {job_id} 群组配置已更新")
        return True

    async def enable_task(self, job_id: str) -> bool:
        """启用任务"""
        if job_id == new_year.JOB_ID and new_year.now() >= new_year.MIDNIGHT:
            return False
        with Session(self.engine) as session:
            statement = select(TaskConfig).where(TaskConfig.job_id == job_id)

            task = session.exec(statement).first()
            if not task:
                self.logger.warning(f"任务 {job_id} 不存在")
                return False
            metadata = session.exec(
                select(ScheduledTaskMetadata).where(ScheduledTaskMetadata.job_id == job_id)
            ).first()
            if metadata and metadata.archived:
                self.logger.warning(f"任务 {job_id} 已归档，不能启用")
                return False

            task.enabled = True
            task.updated_at = int(time.time())

            try:
                self.scheduler.resume_job(job_id)
                self.logger.info(f"任务 {job_id} 已启用")
            except Exception:
                try:
                    self.add_job_to_scheduler(task)
                    self.logger.info(f"任务 {job_id} 已重新添加到调度器并启用")
                except Exception as e:
                    self.logger.error(f"无法将任务 {job_id} 添加到调度器: {e}")
                    session.rollback()
                    return False

            session.add(task)
            session.commit()

            return True

    async def disable_task(self, job_id: str) -> bool:
        """禁用任务（暂停）"""
        with Session(self.engine) as session:
            statement = select(TaskConfig).where(TaskConfig.job_id == job_id)

            task = session.exec(statement).first()
            if not task:
                self.logger.warning(f"任务 {job_id} 不存在")
                return False

            task.enabled = False
            task.updated_at = int(time.time())

            try:
                self.scheduler.pause_job(job_id)
                self.logger.info(f"任务 {job_id} 已禁用")
            except Exception as e:
                self.logger.warning(f"无法在 scheduler 中暂停任务 {job_id}: {e}")

            session.add(task)
            session.commit()
            return True

    async def delete_task(self, job_id: str) -> bool:
        """删除任务"""
        with self._write_transaction() as session:
            if self._active_claim(session, job_id):
                return False
            statement = select(TaskConfig).where(TaskConfig.job_id == job_id)

            task = session.exec(statement).first()
            if not task:
                self.logger.warning(f"任务 {job_id} 不存在")
                return False

            statement = select(TaskGroupMapping).where(TaskGroupMapping.job_id == job_id)
            mappings = session.exec(statement).all()
            for mapping in mappings:
                session.delete(mapping)

            statement = select(ScheduledTaskMetadata).where(ScheduledTaskMetadata.job_id == job_id)
            metadata = session.exec(statement).first()
            if metadata:
                session.delete(metadata)

            for model in (ScheduledTaskAccount, TaskExecutionClaim):
                if row := session.get(model, job_id):
                    session.delete(row)
            session.delete(task)

        self._sync_group_config(job_id, [])

        try:
            self.scheduler.remove_job(job_id)
        except Exception as e:
            self.logger.warning(f"任务 {job_id} 不在调度器中: {e}")

        self.logger.info(f"任务 {job_id} 已删除")
        return True

    @staticmethod
    def _archive(session, task):
        now = int(time.time())
        metadata = session.exec(select(ScheduledTaskMetadata).filter_by(job_id=task.job_id)).first()
        if metadata:
            metadata.archived = True
            metadata.archived_at = metadata.updated_at = now
            session.add(metadata)
        task.enabled = False
        task.next_run_time = None
        task.updated_at = now
        session.add(task)

    def _remove_scheduler_job(self, job_id):
        try:
            self.scheduler.remove_job(job_id)
        except Exception as exc:
            self.logger.debug(f"任务 {job_id} 不在调度器中，无需移除: {exc}")

    async def archive_task(self, job_id: str) -> bool:
        with self._write_transaction() as session:
            task = session.exec(select(TaskConfig).filter_by(job_id=job_id)).first()
            if not task or self._active_claim(session, job_id):
                return False
            self._archive(session, task)
        self._remove_scheduler_job(job_id)
        return True

    async def run_task_now(self, job_id: str) -> TaskRunResult:
        if not self._job_func:
            raise RuntimeError("TaskExecutor 未设置，请先调用 set_job_func()")
        return await self._job_func(job_id)

    def claim_execution(self, job_id: str, timeout: float):
        """Read one consistent snapshot and claim before yielding to a handler."""
        with self._write_transaction() as session:
            task = session.exec(select(TaskConfig).filter_by(job_id=job_id)).first()
            if not task:
                return TaskRunResult(status="skipped", reason="任务不存在")
            metadata = session.exec(select(ScheduledTaskMetadata).filter_by(job_id=job_id)).first()
            if metadata and metadata.archived:
                return TaskRunResult(status="skipped", reason="任务已归档")
            if not task.enabled:
                return TaskRunResult(status="skipped", reason="任务已禁用")
            claim = session.get(TaskExecutionClaim, job_id)
            if claim and claim.expires_at > time.time():
                return TaskRunResult(status="busy")
            if claim and claim.sending and task.trigger_type == "date":
                return TaskRunResult(status="unknown")
            groups = list(session.exec(select(TaskGroupMapping.group_id).filter_by(job_id=job_id)))
            account = self._bound_account(session, job_id)
            if self.is_agent_task(task) and not self._matches_target(metadata, groups):
                return TaskRunResult(status="failed", reason="自动任务目标不一致，请核对目标后重新设置")
            if job_id == new_year.JOB_ID:
                if not new_year.due():
                    return TaskRunResult(status="skipped", reason="元旦任务未到时间或已执行")
                # Consume the one-shot in the same transaction, before any network I/O.
                task.enabled = False
                session.add(task)
            token = uuid.uuid4().hex
            session.merge(TaskExecutionClaim(job_id=job_id, token=token, expires_at=time.time() + timeout + 60))
            return task, metadata, token, account

    def begin_agent_delivery(self, job_id: str, token: str, target_type: str, target_id: str):
        with self._write_transaction() as session:
            claim = session.get(TaskExecutionClaim, job_id)
            task = session.exec(select(TaskConfig).filter_by(job_id=job_id)).first()
            metadata = session.exec(select(ScheduledTaskMetadata).filter_by(job_id=job_id)).first()
            groups = list(session.exec(select(TaskGroupMapping.group_id).filter_by(job_id=job_id)))
            if (
                not claim or claim.token != token or claim.sending or claim.expires_at <= time.time()
                or not task or not task.enabled or not metadata or metadata.archived
                or not self._matches_target(metadata, groups)
                or (metadata.target_type, metadata.target_id) != (target_type, target_id)
            ):
                raise RuntimeError("执行权或投递目标已变更，已取消发送")
            claim.sending = True
            session.add(claim)

    async def get_task(self, job_id: str) -> TaskConfig | None:
        """获取任务配置"""
        with Session(self.engine) as session:
            statement = select(TaskConfig).where(TaskConfig.job_id == job_id)
            return session.exec(statement).first()

    @staticmethod
    def _task_rows(session, enabled, keyword, owner_user_id, include_archived, job_id=None):
        statement = select(TaskConfig, ScheduledTaskMetadata).outerjoin(
            ScheduledTaskMetadata, col(TaskConfig.job_id) == col(ScheduledTaskMetadata.job_id)
        )
        if job_id is not None:
            statement = statement.where(TaskConfig.job_id == job_id)
        if enabled is not None:
            statement = statement.where(TaskConfig.enabled == enabled)
        if keyword:
            statement = statement.where(col(TaskConfig.name).contains(keyword) | col(TaskConfig.job_id).contains(keyword))
        if owner_user_id is not None:
            statement = statement.where(ScheduledTaskMetadata.owner_user_id == str(owner_user_id))
        if not include_archived:
            statement = statement.where(col(ScheduledTaskMetadata.archived).is_not(True))
        return session.exec(statement).all()

    async def list_tasks(
        self,
        enabled: bool | None = None,
        keyword: str | None = None,
        owner_user_id: str | None = None,
        include_archived: bool = False,
    ) -> list[TaskConfig]:
        def read():
            with Session(self.engine) as session:
                rows = self._task_rows(session, enabled, keyword, owner_user_id, include_archived)
                return [task for task, _ in rows]

        return await _run_database(self.engine, read)

    async def list_task_details(self, *, enabled=None, keyword=None, include_archived=False, job_id=None):
        """Fetch a dashboard snapshot in two queries on one connection."""
        def read():
            with Session(self.engine) as session:
                session.connection().exec_driver_sql("BEGIN")
                rows = self._task_rows(session, enabled, keyword, None, include_archived, job_id)
                if not rows:
                    return []
                groups = {task.job_id: [] for task, _ in rows}
                mappings = select(TaskGroupMapping.job_id, TaskGroupMapping.group_id).where(
                    col(TaskGroupMapping.job_id).in_(list(groups))
                ).order_by(col(TaskGroupMapping.group_id))
                for mapped_id, group_id in session.exec(mappings):
                    groups[mapped_id].append(group_id)
                return [(task, groups[task.job_id], metadata) for task, metadata in rows]

        return await _run_database(self.engine, read)

    async def update_task_handler(self, job_id: str, handler_module: str, handler_function: str) -> bool:
        """Migrate a built-in handler without changing schedule, enabled state or targets."""
        with Session(self.engine) as session:
            task = session.exec(select(TaskConfig).where(TaskConfig.job_id == job_id)).first()
            if task is None:
                return False
            task.handler_module = handler_module
            task.handler_function = handler_function
            task.updated_at = int(time.time())
            session.add(task)
            session.commit()
            return True

    async def get_task_metadata(self, job_id: str) -> ScheduledTaskMetadata | None:
        """获取统一自动任务元数据。"""
        with Session(self.engine) as session:
            statement = select(ScheduledTaskMetadata).where(ScheduledTaskMetadata.job_id == job_id)
            return session.exec(statement).first()

    async def get_task_metadata_map(self, job_ids: list[str] | None = None) -> dict[str, ScheduledTaskMetadata]:
        """批量获取任务元数据。"""
        if job_ids == []:
            return {}
        with Session(self.engine) as session:
            statement = select(ScheduledTaskMetadata)
            if job_ids:
                statement = statement.where(col(ScheduledTaskMetadata.job_id).in_(job_ids))
            items = session.exec(statement).all()
            return {item.job_id: item for item in items}

    async def user_can_manage_task(self, job_id: str, user_id: str, is_superuser: bool = False) -> bool:
        """检查用户是否可以管理指定任务。"""
        if is_superuser:
            return await self.get_task(job_id) is not None
        metadata = await self.get_task_metadata(job_id)
        return bool(metadata and metadata.owner_user_id == str(user_id))

    async def get_task_groups(self, job_id: str) -> list[int]:
        """获取任务的推送群组"""
        with Session(self.engine) as session:
            statement = select(TaskGroupMapping).where(TaskGroupMapping.job_id == job_id)
            mappings = session.exec(statement).all()
            return [mapping.group_id for mapping in mappings]

    def _update_run_stats(self, task: TaskConfig, execution_time: int, status: str) -> None:
        task.last_run_time = execution_time
        task.total_runs += 1
        if status == "success":
            task.success_runs += 1
        elif status in {"failed", "timeout", "cancelled", "unknown", "partial"}:
            task.failed_runs += 1

        try:
            job = self.scheduler.get_job(task.job_id)
            task.next_run_time = int(job.next_run_time.timestamp()) if job and job.next_run_time else None
        except Exception as exc:
            self.logger.debug("同步任务 {} next_run_time 失败: {}", task.job_id, exc)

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
        """记录执行结果，成功归档或暂停结果不明的一次性任务。"""
        remove_job = False
        with self._write_transaction() as session:
            if claim_token:
                claim = session.get(TaskExecutionClaim, job_id)
                if not claim or claim.token != claim_token:
                    raise RuntimeError("任务执行权已失效")
                if claim.sending and status in {"timeout", "cancelled", "failed"}:
                    status = "unknown"
                session.delete(claim)
            history = TaskExecutionHistory(
                job_id=job_id,
                execution_time=execution_time,
                status=status,
                duration_ms=duration_ms,
                error_message=error_message,
                error_traceback=error_traceback,
                output_summary=output_summary,
                groups_sent=json.dumps(groups_sent) if groups_sent else None,
                messages_sent=messages_sent,
                scheduled_time=scheduled_time,
            )
            session.add(history)

            statement = select(TaskConfig).where(TaskConfig.job_id == job_id)

            task = session.exec(statement).first()
            if task:
                self._update_run_stats(task, execution_time, status)
                if claim_token and task.trigger_type == "date":
                    if status == "success":
                        self._archive(session, task)
                        remove_job = True
                    elif status in {"unknown", "partial"}:
                        task.enabled = False
                        task.next_run_time = None
                        task.updated_at = int(time.time())
                        remove_job = True
        if remove_job:
            self._remove_scheduler_job(job_id)
        return status

    async def get_execution_history(
        self,
        job_id: str | None = None,
        limit: int = 50,
        status: str | None = None,
    ) -> list[TaskExecutionHistory]:
        """查询执行历史"""
        with Session(self.engine) as session:
            statement = select(TaskExecutionHistory)

            if job_id:
                statement = statement.where(TaskExecutionHistory.job_id == job_id)

            if status:
                statement = statement.where(TaskExecutionHistory.status == status)

            statement = statement.order_by(TaskExecutionHistory.execution_time.desc()).limit(limit)  # type: ignore
            results = session.exec(statement).all()
            return list(results)

    async def get_task_statistics(self, job_id: str) -> dict[str, Any]:
        """获取任务统计信息"""
        with Session(self.engine) as session:
            statement = select(TaskConfig).where(TaskConfig.job_id == job_id)

            task = session.exec(statement).first()
            if not task:
                return {}

            statement = (
                select(TaskExecutionHistory)
                .where(TaskExecutionHistory.job_id == job_id)
                .order_by(TaskExecutionHistory.execution_time.desc())  # type: ignore
                .limit(10)
            )
            recent_history = session.exec(statement).all()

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


    def _on_job_missed(self, event):
        """APScheduler missed事件回调 - 任务因超过 misfire_grace_time 被跳过"""
        job_id = event.job_id
        asyncio.create_task(
            self.log_execution(
                job_id=job_id,
                status="missed",
                execution_time=int(time.time()),
                scheduled_time=int(event.scheduled_run_time.timestamp()) if event.scheduled_run_time else None,
            )
        )
        self.logger.warning(f"任务 {job_id} 执行被跳过 (missed)")

    async def initialize(self):
        """初始化时同步群组配置到EnvConfig"""
        from utils.configs import EnvConfig

        for task, group_ids, metadata in await self.list_task_details():
            if self.is_agent_task(task) and not self._matches_target(metadata, group_ids):
                self.logger.warning("自动任务 {} 目标不一致，重新设置前不会执行", task.job_id)
            config_key = self.JOB_ID_TO_CONFIG_KEY.get(task.job_id)
            if config_key:
                setattr(EnvConfig, config_key, group_ids)
                self.logger.info(f"同步群组配置: {config_key} = {group_ids}")

    def _sync_group_config(self, job_id: str, group_ids: list[int]) -> None:
        """运行期同步群组配置到 EnvConfig"""
        from utils.configs import EnvConfig

        config_key = self.JOB_ID_TO_CONFIG_KEY.get(job_id)
        if config_key:
            setattr(EnvConfig, config_key, group_ids)
            self.logger.info(f"同步群组配置: {config_key} = {group_ids}")
