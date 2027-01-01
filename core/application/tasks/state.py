"""Task state transitions. The caller owns persistence and the clock."""
from dataclasses import dataclass, replace

from core.contracts.tasks import Execution, Lease, ScheduledJob, Task, TaskClaim, TaskRunResult, TaskState

AGENT_MODULE = "plugins.clockwork.agent_task_handler"
AGENT_FUNCTION = "run_agent_task"


@dataclass(frozen=True, slots=True)
class OneShotWindow:
    start: float
    end: float

    def due(self, now: float) -> bool:
        return self.start <= now < self.end


def agent_task(task: Task) -> bool:
    return (task.handler_module, task.handler_function) == (AGENT_MODULE, AGENT_FUNCTION)


def matches_target(metadata, groups):
    if not metadata or not metadata.target_id.isascii() or not metadata.target_id.isdigit():
        return False
    if metadata.target_type == "group":
        return len(groups) == 1 and groups[0] > 0 and str(groups[0]) == metadata.target_id
    return metadata.target_type == "user" and not groups and int(metadata.target_id) > 0


def active(state: TaskState, now: float) -> bool:
    return state.lease is not None and state.lease.expires_at > now


def claim(state: TaskState, token: str, timeout: float, now: float,
          window: OneShotWindow | None = None) -> TaskClaim | TaskRunResult:
    task, meta = state.task, state.metadata
    if not task:
        return TaskRunResult(status="skipped", reason="任务不存在")
    if meta and meta.archived:
        return TaskRunResult(status="skipped", reason="任务已归档")
    if not task.enabled:
        return TaskRunResult(status="skipped", reason="任务已禁用")
    if active(state, now):
        return TaskRunResult(status="busy")
    if state.lease and state.lease.sending and task.trigger_type == "date":
        return TaskRunResult(status="unknown")
    if agent_task(task) and not matches_target(meta, state.groups):
        return TaskRunResult(status="failed", reason="自动任务目标不一致，请核对目标后重新设置")
    if window is not None:
        if not window.due(now):
            return TaskRunResult(status="skipped", reason="不在任务投递时间内")
        # Consume before dispatch. A crashed sender must never be retried.
        task.enabled = False
        task.next_run_time = None
    state.lease = Lease(job_id=task.job_id, token=token, expires_at=now + timeout + 60)
    job = ScheduledJob(meta.owner_user_id, meta.target_type, meta.target_id, meta.prompt,
                       meta.delivery_mode, meta.archived) if meta else None
    return TaskClaim(task.job_id, token, task.handler_module, task.handler_function,
                     agent_task(task), job, state.account, tuple(state.groups))


def begin_delivery(state: TaskState, token: str, target_type: str, target_id: str, now: float):
    lease, meta = state.lease, state.metadata
    if (
        not lease or lease.token != token or lease.sending or lease.expires_at <= now
        or not state.task or not state.task.enabled or not meta or meta.archived
        or not matches_target(meta, state.groups) or not agent_task(state.task)
        or (meta.target_type, meta.target_id) != (target_type, target_id)
    ):
        raise RuntimeError("执行权或投递目标已变更，已取消发送")
    lease.sending = True


def archive(state: TaskState, now: int):
    if state.metadata:
        state.metadata = replace(state.metadata, archived=True, archived_at=now, updated_at=now)
    if state.task:
        state.task = replace(state.task, enabled=False, next_run_time=None, updated_at=now)


def settle(state: TaskState, record: Execution, token: str | None, next_run: int | None, now: int):
    if token is not None:
        if not state.lease or state.lease.token != token:
            raise RuntimeError("任务执行权已失效")
        if state.lease.sending and record.status in {"timeout", "cancelled", "failed"}:
            record.status = "unknown"
        state.lease = None
    state.history.append(record)
    task = state.task
    if not task:
        return False
    task.last_run_time = record.execution_time
    task.next_run_time = next_run
    task.total_runs += 1
    if record.status == "success":
        task.success_runs += 1
    elif record.status in {"failed", "timeout", "cancelled", "unknown", "partial"}:
        task.failed_runs += 1
    if token is not None and task.trigger_type == "date":
        if record.status == "success":
            archive(state, now)
            return True
        if record.status in {"unknown", "partial"}:
            state.task = replace(task, enabled=False, next_run_time=None, updated_at=now)
            return True
    return False
