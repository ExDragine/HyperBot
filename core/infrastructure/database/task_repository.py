"""SQLite storage for Clockwork. No scheduler, transport or task policy."""
from contextlib import asynccontextmanager
from dataclasses import asdict

from sqlalchemy import Engine, delete, select
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.orm import Session

from core.contracts.tasks import Execution, Lease, Task, TaskMetadata, TaskState
from core.infrastructure.async_sqlite import run_repository, write_connection

from .engine import _run_database
from .migrate import upgrade_database
from .schema import ensure_database_performance_indexes, validate_database_schema
from .tasks import (
    ScheduledTaskAccount,
    ScheduledTaskMetadata,
    TaskConfig,
    TaskExecutionClaim,
    TaskExecutionHistory,
    TaskGroupMapping,
)


async def _on_connection(connection, operation):
    if isinstance(connection, AsyncConnection):
        return await connection.run_sync(operation)
    return operation(connection)


def _load(bind, job_id):
    with Session(bind) as session:
        task = session.scalar(select(TaskConfig).filter_by(job_id=job_id))
        meta = session.scalar(select(ScheduledTaskMetadata).filter_by(job_id=job_id))
        account = session.get(ScheduledTaskAccount, job_id)
        lease = session.get(TaskExecutionClaim, job_id)
        groups = list(session.scalars(select(TaskGroupMapping.group_id).filter_by(job_id=job_id)
                                      .order_by(TaskGroupMapping.group_id)))
        return TaskState(
            task=Task(**asdict(task)) if task else None,
            metadata=TaskMetadata(**asdict(meta)) if meta else None,
            groups=groups, account=account.bot_user_id if account else None,
            lease=Lease(**asdict(lease)) if lease else None,
        )


def _save(bind, job_id, original: TaskState, state: TaskState):
    with Session(bind, expire_on_commit=False) as session, session.begin():
        saved_task = None
        for model, old, new in (
            (TaskConfig, original.task, state.task),
            (ScheduledTaskMetadata, original.metadata, state.metadata),
            (TaskExecutionClaim, original.lease, state.lease),
        ):
            if old == new:
                continue
            if new is None:
                session.execute(delete(model).filter_by(job_id=job_id))
            else:
                if new.job_id != job_id:
                    raise ValueError("Task key changed during an edit")
                row = session.merge(model(**asdict(new)))
                if model is TaskConfig:
                    saved_task = row
        if original.account != state.account:
            if state.account is None:
                session.execute(delete(ScheduledTaskAccount).filter_by(job_id=job_id))
            else:
                session.merge(ScheduledTaskAccount(job_id=job_id, bot_user_id=state.account))
        if original.groups != state.groups:
            session.execute(delete(TaskGroupMapping).filter_by(job_id=job_id))
            session.add_all(TaskGroupMapping(job_id=job_id, group_id=group) for group in state.groups)
        session.add_all(TaskExecutionHistory(**asdict(item)) for item in state.history)
        session.flush()
        if isinstance(saved_task, TaskConfig) and state.task is not None:
            state.task.id = saved_task.id


class SqlTaskRepository:
    def __init__(self, engine: Engine):
        self.engine = engine

    async def prepare(self):
        def initialize():
            upgrade_database(self.engine)
            self.ensure_schema()

        await _run_database(self.engine, initialize)

    def ensure_schema(self) -> None:
        """检查迁移后的表结构并维护索引。"""
        validate_database_schema(self.engine, TaskConfig, TaskGroupMapping, TaskExecutionHistory,
                                 ScheduledTaskMetadata, ScheduledTaskAccount, TaskExecutionClaim)
        ensure_database_performance_indexes(self.engine)

    @asynccontextmanager
    async def edit(self, job_id: str):
        from copy import deepcopy

        async with write_connection(self.engine) as connection:
            original = await _on_connection(connection, lambda bind: _load(bind, job_id))
            state = deepcopy(original)
            yield state
            if state != original:
                await _on_connection(connection, lambda bind: _save(bind, job_id, original, state))

    async def account(self, job_id: str) -> str | None:
        def query(bind):
            with Session(bind) as session:
                return session.scalar(select(ScheduledTaskAccount.bot_user_id).filter_by(job_id=job_id))

        return await run_repository(self.engine, query)

    @staticmethod
    def _task_rows(session, enabled, keyword, owner_user_id, include_archived, job_id=None):
        statement = select(TaskConfig, ScheduledTaskMetadata).outerjoin(
            ScheduledTaskMetadata, TaskConfig.job_id == ScheduledTaskMetadata.job_id
        )
        if job_id is not None:
            statement = statement.where(TaskConfig.job_id == job_id)
        if enabled is not None:
            statement = statement.where(TaskConfig.enabled == enabled)
        if keyword:
            statement = statement.where(TaskConfig.name.contains(keyword) | TaskConfig.job_id.contains(keyword))
        if owner_user_id is not None:
            statement = statement.where(ScheduledTaskMetadata.owner_user_id == str(owner_user_id))
        if not include_archived:
            statement = statement.where(ScheduledTaskMetadata.archived.is_not(True))
        return session.execute(statement).all()

    async def details(self, *, owner_user_id=None, enabled=None, keyword=None, include_archived=False, job_id=None):
        """Fetch task details in two queries on one connection."""
        def read():
            with Session(self.engine) as session:
                session.connection().exec_driver_sql("BEGIN")
                rows = self._task_rows(session, enabled, keyword, owner_user_id, include_archived, job_id)
                if not rows:
                    return []
                groups = {task.job_id: [] for task, _ in rows}
                mappings = select(TaskGroupMapping.job_id, TaskGroupMapping.group_id).where(
                    TaskGroupMapping.job_id.in_(list(groups))
                ).order_by(TaskGroupMapping.group_id)
                for mapped_id, group_id in session.execute(mappings):
                    groups[mapped_id].append(group_id)
                return [(Task(**asdict(task)), groups[task.job_id], TaskMetadata(**asdict(meta)) if meta else None)
                        for task, meta in rows]

        return await _run_database(self.engine, read)

    async def metadata(self, job_ids):
        def query(bind):
            with Session(bind) as session:
                stmt = select(ScheduledTaskMetadata)
                if job_ids is not None:
                    stmt = stmt.where(ScheduledTaskMetadata.job_id.in_(job_ids))
                return {row.job_id: TaskMetadata(**asdict(row)) for row in session.scalars(stmt)}

        return await run_repository(self.engine, query)

    async def history(self, job_id, limit, status):
        def query(bind):
            with Session(bind) as session:
                stmt = select(TaskExecutionHistory)
                if job_id:
                    stmt = stmt.where(TaskExecutionHistory.job_id == job_id)
                if status:
                    stmt = stmt.where(TaskExecutionHistory.status == status)
                stmt = stmt.order_by(TaskExecutionHistory.execution_time.desc(), TaskExecutionHistory.id.desc())
                return [Execution(**asdict(row)) for row in session.scalars(stmt.limit(limit))]

        return await run_repository(self.engine, query)
