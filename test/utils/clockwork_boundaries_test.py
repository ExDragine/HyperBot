# ruff: noqa: S101
"""Run the task use cases without a database, plugin host or timer library."""
import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from unittest.mock import AsyncMock

import pytest

from core.application.tasks.manager import TaskManager
from core.contracts.tasks import TaskClaim, TaskState


class MemoryStore:
    def __init__(self):
        self.rows = {}
        self.fail_commit = False
        self.lock = asyncio.Lock()

    @asynccontextmanager
    async def edit(self, key):
        async with self.lock:
            state = deepcopy(self.rows.get(key, TaskState()))
            yield state
            if self.fail_commit:
                raise OSError("commit")
            self.rows[key] = deepcopy(state)

    async def details(self):
        return [(s.task, s.groups, s.metadata) for s in self.rows.values() if s.task]


class Timer:
    def __init__(self):
        self.jobs = {}

    def install(self, task):
        self.jobs[task.job_id] = task.trigger_type
        if task.trigger_type == "invalid":
            raise ValueError("trigger")

    def remove(self, job_id):
        self.jobs.pop(job_id, None)

    def next_run(self, job_id):
        raise RuntimeError("timer offline")


@pytest.fixture
def manager():
    return TaskManager(MemoryStore(), Timer(), AsyncMock(return_value=True), clock=lambda: 100)


@pytest.mark.asyncio
async def test_commit_and_timer_failures_restore_both_sides(manager):
    await manager.register_task("a", "a", "module", "handler", "cron", {}, [9])
    assert not await manager.update_task_trigger("a", "invalid", {})
    assert manager.schedule.jobs == {"a": "cron"}
    assert manager.store.rows["a"].task.trigger_type == "cron"
    manager.store.fail_commit = True
    with pytest.raises(OSError, match="commit"):
        await manager.delete_task("a")
    assert manager.schedule.jobs == {"a": "cron"}
    with pytest.raises(OSError, match="commit"):
        await manager.register_task("b", "b", "module", "handler", "cron", {}, [])
    assert "b" not in manager.schedule.jobs
    assert "b" not in manager.store.rows


@pytest.mark.asyncio
async def test_restore_continues_after_a_broken_trigger(manager):
    for key in ("a", "b"):
        await manager.register_task(key, key, "module", "handler", "cron", {}, [])
    manager.store.rows["a"].task.trigger_type = "invalid"
    manager.schedule.jobs.clear()
    await manager.restore()
    assert manager.schedule.jobs == {"b": "cron"}


@pytest.mark.asyncio
async def test_lease_and_uncertain_delivery_survive_timer_outage(manager):
    await manager.register_scheduled_task(
        job_id="a", name="a", prompt="test", trigger_type="date", trigger_args={},
        owner_user_id="1", target_type="group", target_id=7, bot_user_id="2",
    )
    claim, other = await asyncio.gather(manager.claim_execution("a", 30), manager.claim_execution("a", 30))
    assert isinstance(claim, TaskClaim) and claim.groups == (7,)
    assert other.status == "busy"
    with pytest.raises(RuntimeError):
        await manager.begin_agent_delivery("a", claim.token, "group", "8")
    await manager.begin_agent_delivery("a", claim.token, "group", "7")
    status = await manager.log_execution("a", "timeout", 111, claim_token=claim.token)
    assert status == "unknown"
    row = manager.store.rows["a"]
    assert row.history[-1].status == "unknown"
    assert row.lease is None and not row.task.enabled
    assert (await manager.claim_execution("a", 30)).status == "skipped"
    assert not manager.schedule.jobs
