"""Scheduled execution crosses the storage boundary as immutable snapshots."""

import time
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from typing import Literal, Protocol


@dataclass(slots=True)
class TaskRunResult:
    """任务 handler 返回给 TaskExecutor 的结构化结果。"""

    groups_sent: list[int] | None = None
    messages_sent: int = 0
    output_summary: str | None = None
    status: Literal["success", "failed", "timeout", "skipped", "busy", "unknown", "partial"] = "success"
    reason: str | None = None

    def __bool__(self) -> bool:
        return self.status == "success"

    @property
    def message(self) -> str:
        if self.reason:
            return self.reason
        if self.status == "success":
            return f"执行成功，已发送 {self.messages_sent} 条消息" if self.messages_sent else "执行成功，本次未发送消息"
        if self.messages_sent:
            return f"部分投递成功，已发送 {self.messages_sent} 条消息"
        return {
            "failed": "执行失败，请查看任务历史",
            "timeout": "执行超时，请查看任务历史",
            "skipped": "任务未执行",
            "busy": "任务正在执行，请勿重复触发",
            "unknown": "投递结果不明，请先核对发送记录",
            "partial": "仅部分投递成功",
        }[self.status]


@dataclass(frozen=True, slots=True)
class ScheduledJob:
    owner_user_id: str
    target_type: str
    target_id: str
    prompt: str
    delivery_mode: str
    archived: bool


@dataclass(frozen=True, slots=True)
class TaskClaim:
    job_id: str
    token: str
    handler_module: str
    handler_function: str
    is_agent: bool
    metadata: ScheduledJob | None
    bot_user_id: str | None
    groups: tuple[int, ...] = ()


class DeliveryLease(Protocol):
    async def begin_agent_delivery(self, job_id: str, token: str, target_type: str, target_id: str) -> None: ...


class TaskExecutionStore(Protocol):
    async def claim_execution(self, job_id: str, timeout: float) -> TaskClaim | TaskRunResult: ...

    async def log_execution(
        self, job_id: str, status: str, execution_time: int, *, duration_ms: int | None = None,
        error_message: str | None = None, error_traceback: str | None = None,
        output_summary: str | None = None, groups_sent: list[int] | None = None,
        messages_sent: int = 0, claim_token: str | None = None,
    ) -> str: ...


class TaskDispatcher(Protocol):
    async def __call__(self, claim: TaskClaim, /) -> TaskRunResult: ...


@dataclass(slots=True, kw_only=True)
class Task:
    id: int | None = None
    job_id: str
    name: str
    description: str | None = None
    handler_module: str
    handler_function: str
    trigger_type: str
    trigger_args: str
    enabled: bool = True
    misfire_grace_time: int = 60
    created_at: int = field(default_factory=lambda: int(time.time()))
    updated_at: int = field(default_factory=lambda: int(time.time()))
    last_run_time: int | None = None
    next_run_time: int | None = None
    total_runs: int = 0
    success_runs: int = 0
    failed_runs: int = 0


@dataclass(slots=True, kw_only=True)
class Execution:
    id: int | None = None
    job_id: str
    execution_time: int
    status: str
    duration_ms: int | None = None
    error_message: str | None = None
    error_traceback: str | None = None
    output_summary: str | None = None
    groups_sent: str | None = None
    messages_sent: int = 0
    scheduled_time: int | None = None


@dataclass(slots=True, kw_only=True)
class TaskMetadata:
    id: int | None = None
    job_id: str
    owner_user_id: str
    target_type: str
    target_id: str
    prompt: str
    archived: bool = False
    archived_at: int | None = None
    created_from: str = 'tool'
    delivery_mode: str = 'final'
    created_at: int = field(default_factory=lambda: int(time.time()))
    updated_at: int = field(default_factory=lambda: int(time.time()))


@dataclass(slots=True, kw_only=True)
class Lease:
    job_id: str
    token: str
    expires_at: float
    sending: bool = False

@dataclass(slots=True)
class TaskState:
    task: Task | None = None
    groups: list[int] = field(default_factory=list)
    metadata: TaskMetadata | None = None
    account: str | None = None
    lease: Lease | None = None
    history: list[Execution] = field(default_factory=list)


class TaskRepository(Protocol):
    async def prepare(self) -> None: ...
    def edit(self, job_id: str) -> AbstractAsyncContextManager[TaskState]: ...
    async def account(self, job_id: str) -> str | None: ...
    async def details(self, *, enabled: bool | None = None, keyword: str | None = None,
                      owner_user_id: str | None = None, include_archived: bool = False,
                      job_id: str | None = None) -> list[tuple[Task, list[int], TaskMetadata | None]]: ...
    async def metadata(self, job_ids: list[str] | None) -> dict[str, TaskMetadata]: ...
    async def history(self, job_id: str | None, limit: int, status: str | None) -> list[Execution]: ...


class Schedule(Protocol):
    def install(self, task: Task) -> None: ...
    def remove(self, job_id: str) -> None: ...
    def next_run(self, job_id: str) -> int | None: ...
