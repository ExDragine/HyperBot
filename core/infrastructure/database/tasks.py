import datetime

from sqlalchemy import Float
from sqlalchemy.orm import Mapped, mapped_column

from core.infrastructure.database.base import Base


class TaskConfig(Base, kw_only=True):
    __tablename__ = "taskconfig"
    """定时任务配置表"""

    id: Mapped[int | None] = mapped_column(default=None, primary_key=True, nullable=False)
    job_id: Mapped[str] = mapped_column(unique=True, index=True)
    name: Mapped[str] = mapped_column(index=True)
    description: Mapped[str | None] = mapped_column(default=None)

    handler_module: Mapped[str] = mapped_column()
    handler_function: Mapped[str] = mapped_column()

    trigger_type: Mapped[str] = mapped_column()
    trigger_args: Mapped[str] = mapped_column()

    enabled: Mapped[bool] = mapped_column(default=True, index=True)
    misfire_grace_time: Mapped[int] = mapped_column(default=60)

    created_at: Mapped[int] = mapped_column(default_factory=lambda: int(datetime.datetime.now().timestamp()))
    updated_at: Mapped[int] = mapped_column(default_factory=lambda: int(datetime.datetime.now().timestamp()))

    last_run_time: Mapped[int | None] = mapped_column(default=None)
    next_run_time: Mapped[int | None] = mapped_column(default=None)
    total_runs: Mapped[int] = mapped_column(default=0)
    success_runs: Mapped[int] = mapped_column(default=0)
    failed_runs: Mapped[int] = mapped_column(default=0)


class TaskGroupMapping(Base, kw_only=True):
    __tablename__ = "taskgroupmapping"
    """任务与群组的多对多关联表"""

    id: Mapped[int | None] = mapped_column(default=None, primary_key=True, nullable=False)
    job_id: Mapped[str] = mapped_column(index=True)
    group_id: Mapped[int] = mapped_column(index=True)

    enabled: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[int] = mapped_column(default_factory=lambda: int(datetime.datetime.now().timestamp()))


class TaskExecutionHistory(Base, kw_only=True):
    __tablename__ = "taskexecutionhistory"
    """任务执行历史记录表"""

    id: Mapped[int | None] = mapped_column(default=None, primary_key=True, nullable=False)
    job_id: Mapped[str] = mapped_column(index=True)

    execution_time: Mapped[int] = mapped_column(index=True)
    status: Mapped[str] = mapped_column()

    duration_ms: Mapped[int | None] = mapped_column(default=None)
    error_message: Mapped[str | None] = mapped_column(default=None)
    error_traceback: Mapped[str | None] = mapped_column(default=None)
    output_summary: Mapped[str | None] = mapped_column(default=None)

    groups_sent: Mapped[str | None] = mapped_column(default=None)
    messages_sent: Mapped[int] = mapped_column(default=0)

    scheduled_time: Mapped[int | None] = mapped_column(default=None)


class ScheduledTaskMetadata(Base, kw_only=True):
    __tablename__ = "scheduledtaskmetadata"
    """用户自动任务元数据。

    TaskConfig 仍负责 APScheduler 调度，ScheduledTaskMetadata 保存普通用户
    自动任务需要的 owner、投递目标和 Agent prompt。
    """

    id: Mapped[int | None] = mapped_column(default=None, primary_key=True, nullable=False)
    job_id: Mapped[str] = mapped_column(unique=True, index=True)
    owner_user_id: Mapped[str] = mapped_column(index=True)
    target_type: Mapped[str] = mapped_column(index=True)
    target_id: Mapped[str] = mapped_column(index=True)
    prompt: Mapped[str] = mapped_column()
    archived: Mapped[bool] = mapped_column(default=False, index=True)
    archived_at: Mapped[int | None] = mapped_column(default=None, index=True)
    created_from: Mapped[str] = mapped_column(default="tool", index=True)
    delivery_mode: Mapped[str] = mapped_column(default="final")
    created_at: Mapped[int] = mapped_column(default_factory=lambda: int(datetime.datetime.now().timestamp()))
    updated_at: Mapped[int] = mapped_column(default_factory=lambda: int(datetime.datetime.now().timestamp()))


class ScheduledTaskAccount(Base, kw_only=True):
    __tablename__ = "scheduledtaskaccount"
    """Keep account bindings separate so existing task metadata requires no column migration."""

    job_id: Mapped[str] = mapped_column(primary_key=True)
    bot_user_id: Mapped[str] = mapped_column()


class TaskExecutionClaim(Base, kw_only=True):
    __tablename__ = "taskexecutionclaim"
    """Persist ownership across scheduler and manual execution entry points."""

    job_id: Mapped[str] = mapped_column(primary_key=True)
    token: Mapped[str] = mapped_column()
    expires_at: Mapped[float] = mapped_column(Float)
    sending: Mapped[bool] = mapped_column(default=False)
