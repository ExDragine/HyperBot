# ruff: noqa: S101

import asyncio
import importlib
import threading
import types
from typing import cast
from unittest.mock import AsyncMock

import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from core.adapters.scheduler.dispatch import HandlerDispatcher
from core.bootstrap import services
from core.contracts import AgentArtifact, ConversationRef
from core.contracts.agent_context import AgentContext
from core.contracts.tasks import TaskRunResult
from core.runtime.runtime_gateway import HyperBotRuntime

task_manager_module = importlib.import_module("core.adapters.scheduler.task_manager")
task_models_module = importlib.import_module("core.infrastructure.database.tasks")
agent_task_handler_module = importlib.import_module("plugins.clockwork.agent_task_handler")

make_manager = task_manager_module.build_task_manager
TaskConfig = task_models_module.TaskConfig
TaskExecutionHistory = task_models_module.TaskExecutionHistory
TaskGroupMapping = task_models_module.TaskGroupMapping
ScheduledTaskMetadata = task_models_module.ScheduledTaskMetadata


def test_task_schema_rejects_missing_output_summary(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'old-tasks.db'}")
    TaskExecutionHistory.__table__.create(engine)
    with engine.begin() as conn:
        conn.exec_driver_sql("ALTER TABLE taskexecutionhistory DROP COLUMN output_summary")
    manager = make_manager(DummyScheduler(), engine)
    with pytest.raises(RuntimeError, match="缺少列 output_summary"):
        manager.store.ensure_schema()
    with engine.connect() as conn:
        columns = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(taskexecutionhistory)")}
    assert "output_summary" not in columns


def test_cenc_is_not_a_clockwork_task_anymore():
    task_handlers_module = importlib.import_module("plugins.clockwork.task_handlers")

    assert not hasattr(task_handlers_module, "eq_cenc")


class DummyScheduler:
    def __init__(self):
        self.jobs = {}
        self.listeners = []

    def add_listener(self, func, *_args, **_kwargs):
        self.listeners.append(func)

    def add_job(self, func, trigger, id, args, misfire_grace_time, replace_existing, **trigger_args):
        self.jobs[id] = {
            "func": func,
            "trigger": trigger,
            "args": args,
            "misfire_grace_time": misfire_grace_time,
            "trigger_args": trigger_args,
        }

    def pause_job(self, job_id):
        self.jobs[job_id]["paused"] = True

    def resume_job(self, job_id):
        if job_id not in self.jobs:
            raise RuntimeError("missing job")
        self.jobs[job_id]["paused"] = False

    def reschedule_job(self, job_id, trigger, **trigger_args):
        if job_id not in self.jobs:
            raise RuntimeError("missing job")
        self.jobs[job_id]["trigger"] = trigger
        self.jobs[job_id]["trigger_args"] = trigger_args

    def remove_job(self, job_id):
        self.jobs.pop(job_id, None)

    def get_job(self, job_id):
        return types.SimpleNamespace(next_run_time=None)


@pytest.fixture
def task_manager(tmp_path):
    engine = create_engine("sqlite://")
    TaskConfig.metadata.create_all(engine)
    TaskGroupMapping.metadata.create_all(engine)
    TaskExecutionHistory.metadata.create_all(engine)
    ScheduledTaskMetadata.metadata.create_all(engine)
    scheduler = DummyScheduler()
    manager = make_manager(cast(AsyncIOScheduler, scheduler), engine)
    manager.set_job_func(lambda job_id: None)
    return manager


@pytest.mark.asyncio
async def test_register_and_update_task(task_manager):
    task = await task_manager.register_task(
        job_id="job1",
        name="Task",
        handler_module="module",
        handler_function="func",
        trigger_type="interval",
        trigger_args={"minutes": 5},
        group_ids=[1, 1, 2],
    )
    assert task.job_id == "job1"
    assert "job1" in task_manager.schedule.scheduler.jobs

    duplicate = await task_manager.register_task(
        job_id="job1",
        name="Task",
        handler_module="module",
        handler_function="func",
        trigger_type="interval",
        trigger_args={"minutes": 5},
        group_ids=[1],
    )
    assert duplicate.job_id == "job1"

    assert await task_manager.update_task_trigger("job1", "cron", {"hour": "1"}) in {True, False}

    assert await task_manager.update_task_groups("job1", [3, 3]) in {True, False}
    groups = await task_manager.get_task_groups("job1")
    assert groups == [3]


@pytest.mark.asyncio
async def test_register_scheduled_task_metadata_and_permissions(task_manager):
    await task_manager.register_scheduled_task(
        job_id="scheduled_1",
        name="Auto",
        bot_user_id="99",
        prompt="Say hi",
        trigger_type="interval",
        trigger_args={"minutes": 5},
        owner_user_id="123",
        target_type="group",
        target_id="456",
    )

    metadata = await task_manager.get_task_metadata("scheduled_1")
    assert metadata is not None
    assert metadata.owner_user_id == "123"
    assert metadata.target_type == "group"
    assert metadata.target_id == "456"
    assert await task_manager.user_can_manage_task("scheduled_1", "123")
    assert not await task_manager.user_can_manage_task("scheduled_1", "999")


@pytest.mark.asyncio
async def test_log_execution_updates_stats(task_manager):
    await task_manager.register_task(
        job_id="job2",
        name="Task",
        handler_module="module",
        handler_function="func",
        trigger_type="interval",
        trigger_args={"minutes": 1},
        group_ids=[],
    )
    await task_manager.log_execution(job_id="job2", status="success", execution_time=123)
    stats = await task_manager.get_task_statistics("job2")
    assert stats["success_runs"] == 1


@pytest.mark.asyncio
async def test_task_executor_execute_paths(monkeypatch, task_manager):
    handler_called = {"count": 0}

    async def handler(**kwargs):
        handler_called["count"] += 1
        return TaskRunResult(groups_sent=[9], messages_sent=2, output_summary="ok")

    await task_manager.register_task(
        job_id="job3",
        name="Task",
        handler_module="module",
        handler_function="func",
        trigger_type="interval",
        trigger_args={"minutes": 1},
        group_ids=[],
    )

    executor = services.task_executor(task_manager)

    monkeypatch.setattr(executor.dispatch, "_load_handler", lambda m, f: handler)
    await executor.execute("job3")
    assert handler_called["count"] == 1
    stats = await task_manager.get_task_statistics("job3")
    assert stats["recent_history"][0]["output_summary"] == "ok"

    async def failing_handler(**kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(executor.dispatch, "_load_handler", lambda m, f: failing_handler)
    await executor.execute("job3")
    history = await task_manager.get_execution_history("job3")
    assert history[0].status in {"failed", "success"}
    failed_history = [record for record in history if record.status == "failed"]
    assert failed_history
    assert "RuntimeError: boom" in (failed_history[0].error_traceback or "")


@pytest.mark.asyncio
async def test_date_scheduled_task_archives_after_success(monkeypatch, task_manager):
    async def handler(**kwargs):
        return TaskRunResult(messages_sent=1, output_summary="done")

    await task_manager.register_scheduled_task(
        job_id="scheduled_date",
        bot_user_id="99",
        name="One shot",
        prompt="Do once",
        trigger_type="date",
        trigger_args={"run_date": "2099-01-01T00:00:00+08:00"},
        owner_user_id="1",
        target_type="user",
        target_id="1",
    )

    executor = services.task_executor(task_manager)
    monkeypatch.setattr(executor.dispatch, "_load_handler", lambda m, f: handler)
    await executor.execute("scheduled_date")

    metadata = await task_manager.get_task_metadata("scheduled_date")
    task = await task_manager.get_task("scheduled_date")
    assert metadata is not None and metadata.archived is True
    assert task is not None and task.enabled is False
    assert "scheduled_date" not in task_manager.schedule.scheduler.jobs


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["failed", "timeout"])
async def test_agent_failure_is_not_delivered_or_archived(monkeypatch, task_manager, failure):
    await task_manager.register_scheduled_task(
        job_id="failed_date", name="One shot", prompt="Do once", trigger_type="date",
        trigger_args={"run_date": "2099-01-01T00:00:00+08:00"},
        owner_user_id="1", target_type="group", target_id="20", bot_user_id="99",
    )

    class FailingCognitive:
        async def chat_agent(self, *_args, **_kwargs):
            return {"error": "ModelTimeoutError", "status": failure,
                    "response": {"messages": [types.SimpleNamespace(text="请求超时")]}}

    async def unexpected_delivery(*_args):
        pytest.fail("An unsuccessful task must not deliver a success response")

    monkeypatch.setattr(services.host(), "tasks", task_manager)
    monkeypatch.setattr(agent_task_handler_module, "resolve_qq_bot", {"99": object()}.__getitem__)
    monkeypatch.setattr(agent_task_handler_module, "AcpRuntime", lambda: HyperBotRuntime(FailingCognitive()))
    monkeypatch.setattr(agent_task_handler_module, "_send_final_text", unexpected_delivery)
    executor = services.task_executor(task_manager)
    monkeypatch.setattr(executor.dispatch, "_load_handler", lambda *_args: agent_task_handler_module.run_agent_task)
    await executor.execute("failed_date")
    metadata = await task_manager.get_task_metadata("failed_date")
    assert metadata is not None and not metadata.archived
    history = await task_manager.get_execution_history("failed_date")
    assert history[0].status == failure
    assert history[0].messages_sent == 0


@pytest.mark.asyncio
async def test_cancelled_task_is_recorded_and_cancellation_propagates(monkeypatch, task_manager):
    await task_manager.register_task(
        job_id="cancelled", name="Cancelable", handler_module="module", handler_function="func",
        trigger_type="interval", trigger_args={"minutes": 1}, group_ids=[],
    )

    async def cancelled(**kwargs):
        raise asyncio.CancelledError

    executor = services.task_executor(task_manager)
    monkeypatch.setattr(executor.dispatch, "_load_handler", lambda *_args: cancelled)
    with pytest.raises(asyncio.CancelledError):
        await executor.execute("cancelled")
    history = await task_manager.get_execution_history("cancelled")
    assert history[0].status == "cancelled"


@pytest.mark.asyncio
@pytest.mark.parametrize(("job_id", "legacy"), [
    ("daily_news", "plugins.clockwork.task_handlers"),
    ("daily_news", "plugins.news.scheduler"),
    ("custom_news", "hyperbot.adapters.news.scheduler"),
])
async def test_daily_news_handler_migrates_before_restore(task_manager, monkeypatch, job_id, legacy):
    task = await task_manager.register_task(
        job_id=job_id, name="News", handler_module=legacy, handler_function="daily_news",
        trigger_type="cron", trigger_args={"hour": "17"}, group_ids=[202], enabled=False,
    )
    await task_manager_module.migrate_news_handler(task_manager)
    await task_manager_module.migrate_news_handler(task_manager)
    restored = await task_manager.get_task(job_id)
    assert restored.handler_module == "core.adapters.news.scheduler"
    assert not restored.enabled and restored.trigger_args == task.trigger_args
    assert await task_manager.get_task_groups(job_id) == [202]
    scheduler_module = importlib.import_module(restored.handler_module)
    expected = TaskRunResult(groups_sent=[202], messages_sent=1, output_summary="news ready")
    run = AsyncMock(return_value=expected)
    monkeypatch.setattr(scheduler_module, "daily_news", run)
    await task_manager.enable_task(job_id)
    result = await services.task_executor(task_manager).execute(job_id)
    run.assert_awaited_once_with(job_id=job_id, group_ids=(202,))
    assert result is expected


@pytest.mark.asyncio
async def test_agent_task_final_group_delivery_mentions_owner(monkeypatch, task_manager):
    calls = []
    agent_calls = []
    await task_manager.register_scheduled_task(
        job_id="scheduled_1", name="提醒", target_type="group", target_id="123",
        owner_user_id="456", prompt="提醒我喝水", trigger_type="date", bot_user_id="99",
        trigger_args={"run_date": "2099-01-01T00:00:00+08:00"},
    )
    task_manager.set_job_func(services.task_executor(task_manager).execute)

    class DummyCognitive:
        async def chat_agent(self, *_args, **kwargs):
            agent_calls.append(kwargs)
            return {
                "artifacts": [],
                "response": {"messages": [types.SimpleNamespace(text="该喝水了")]},
            }

    class DummyBot:
        async def send_group_message(self, **kwargs):
            calls.append(kwargs)
            return types.SimpleNamespace(message_seq=77)

    monkeypatch.setattr(services.host(), "tasks", task_manager)
    monkeypatch.setattr(agent_task_handler_module, "AcpRuntime", lambda: HyperBotRuntime(DummyCognitive()))
    monkeypatch.setattr(agent_task_handler_module, "resolve_qq_bot", {"99": DummyBot()}.__getitem__)

    result = await agent_task_handler_module.run_agent_task("scheduled_1")

    assert agent_calls[0]["job_prompt"] == "scheduled-task"
    assert result.messages_sent == 1
    assert result.groups_sent == [123]
    assert len(calls) == 1
    assert calls[0]["group_id"] == 123
    assert [segment.type for segment in calls[0]["message"]] == ["mention", "text"]
    assert calls[0]["message"][0].data == {"user_id": 456}
    assert calls[0]["message"][1].data == {"text": " 该喝水了"}


@pytest.mark.asyncio
async def test_handler_failed_delivery_is_recorded_as_failure(monkeypatch, task_manager):
    async def handler(**kwargs):
        return TaskRunResult(status="failed", groups_sent=[9], messages_sent=1, output_summary="partial delivery")

    await task_manager.register_task(
        job_id="news_partial", name="News", handler_module="module", handler_function="func",
        trigger_type="interval", trigger_args={"minutes": 1}, group_ids=[9, 10],
    )
    executor = services.task_executor(task_manager)
    monkeypatch.setattr(executor.dispatch, "_load_handler", lambda m, f: handler)
    await executor.execute("news_partial")
    stats = await task_manager.get_task_statistics("news_partial")
    assert stats["failed_runs"] == 1
    assert stats["success_runs"] == 0
    history = await task_manager.get_execution_history("news_partial")
    assert history[0].status == "failed"
    assert history[0].messages_sent == 1
    assert history[0].output_summary == "partial delivery"


@pytest.mark.asyncio
@pytest.mark.parametrize("delivered,expected", [([], "failed"), ([9], "failed"), ([9, 10], "success")])
async def test_news_scheduler_reports_persisted_delivery_outcome(monkeypatch, delivered, expected):
    from unittest.mock import AsyncMock

    from core.adapters.news import scheduler
    from core.application.news.config import NewsConfig

    repository = types.SimpleNamespace(deliveries=AsyncMock(return_value=[
        {"target": str(group), "state": "sent" if group in delivered else "failed"}
        for group in (9, 10)
    ]))
    monkeypatch.setattr(scheduler, "generate", AsyncMock(return_value=(
        NewsConfig(), repository, {"id": "r", "status": "ready"},
    )))
    monkeypatch.setattr(scheduler, "deliver", AsyncMock(return_value=[]))
    manager = types.SimpleNamespace(get_task_groups=AsyncMock(return_value=[9, 10]))
    monkeypatch.setattr(services.host(), "tasks", manager)
    result = await scheduler.daily_news()
    assert result.status == expected
    assert result.messages_sent == 0


async def _register_once(manager, job_id="once", *, target_type="group", account="99"):
    await manager.register_scheduled_task(
        job_id=job_id, name="One shot", prompt="test", trigger_type="date",
        trigger_args={"run_date": "2099-01-01T00:00:00+08:00"},
        owner_user_id="10", target_type=target_type, target_id="20", bot_user_id=account,
    )


async def test_claim_is_an_immutable_snapshot_and_delivery_still_rechecks_storage(task_manager):
    from dataclasses import FrozenInstanceError

    from core.contracts.tasks import ScheduledJob, TaskClaim

    await _register_once(task_manager)
    claim = (await task_manager.claim_execution("once", 60))
    assert isinstance(claim, TaskClaim)
    assert claim.metadata == ScheduledJob("10", "group", "20", "test", "final", False)
    assert claim.is_agent and claim.bot_user_id == "99"
    with pytest.raises(FrozenInstanceError):
        claim.metadata.target_id = "30"
    await task_manager.disable_task("once")
    with pytest.raises(RuntimeError, match="执行权或投递目标"):
        await task_manager.begin_agent_delivery("once", claim.token, "group", "20")


async def test_automatic_group_update_changes_context_media_final_send_and_history(task_manager, monkeypatch):
    await _register_once(task_manager, account="99")
    task_manager.set_job_func(services.task_executor(task_manager).execute)
    receipt = AgentArtifact("image", b"chart", "image/png")
    chat = AsyncMock(return_value={
        "response": {"messages": [types.SimpleNamespace(text="ok")]},
        "artifacts": [receipt, {"type": "file", "path": "untrusted.txt"}],
        "uni_messages": [receipt],
    })
    artifact = types.SimpleNamespace(send=AsyncMock())
    bot = types.SimpleNamespace(
        self_id="99", send_group_message=AsyncMock(),
        get_group_list=AsyncMock(return_value=[types.SimpleNamespace(group_id=30)]),
    )
    monkeypatch.setattr(task_manager_module, "resolve_qq_bot", {"99": bot}.__getitem__)
    assert not await task_manager.update_task_groups("once", [40])
    assert await task_manager.get_task_groups("once") == [20]
    assert (await task_manager.get_task_metadata("once")).target_id == "20"
    module = agent_task_handler_module
    monkeypatch.setattr(services.host(), "tasks", task_manager)
    monkeypatch.setattr(module, "resolve_qq_bot", {"99": bot}.__getitem__)
    monkeypatch.setattr(module, "AcpRuntime", lambda: HyperBotRuntime(types.SimpleNamespace(chat_agent=chat)))
    def build_messages(artifacts):
        assert artifacts == (receipt,)
        return [artifact]

    monkeypatch.setattr(module, "qq_artifact_messages", build_messages)
    assert await task_manager.update_task_groups("once", [30, 30])
    assert (await task_manager.get_task_metadata("once")).target_id == "30"
    assert await task_manager.get_task_groups("once") == [30]
    result = await task_manager.run_task_now("once")
    assert result.status == "success" and result.messages_sent == 2
    assert chat.await_args.kwargs["group_id"] == 30
    assert chat.await_args.kwargs["conversation"].account_id == "99"
    assert artifact.send.await_args.kwargs["bot"] is bot
    assert artifact.send.await_args.kwargs["target"].id == "30"
    assert bot.send_group_message.await_args.kwargs["group_id"] == 30
    assert (await task_manager.get_execution_history("once"))[0].groups_sent == "[30]"


async def test_invalid_automatic_targets_do_not_corrupt_mappings_or_run(task_manager, monkeypatch):
    monkeypatch.setattr(task_manager, "_can_reach_group", AsyncMock(return_value=True))
    await _register_once(task_manager)
    await _register_once(task_manager, "dm", target_type="user")
    with pytest.raises(FileExistsError):
        await _register_once(task_manager, "once", target_type="user")
    for groups in ([], [30, 40], [-1], [0]):
        assert not await task_manager.update_task_groups("once", groups)
    assert not await task_manager.update_task_groups("dm", [30])
    assert await task_manager.get_task_groups("dm") == []
    assert await task_manager.get_task_groups("once") == [20]
    with Session(task_manager.store.engine) as session:
        session.add(TaskGroupMapping(job_id="once", group_id=30))
        session.commit()
    executor = services.task_executor(task_manager)
    handler = AsyncMock()
    monkeypatch.setattr(executor.dispatch, "_load_handler", lambda *_: handler)
    result = await executor.execute("once")
    assert result.status == "failed" and "目标不一致" in result.message
    handler.assert_not_called()
    assert await task_manager.update_task_groups("once", [30])
    assert (await task_manager.get_task_metadata("once")).target_id == "30"


async def test_retarget_failure_rolls_back_both_target_and_mapping(task_manager, monkeypatch):
    monkeypatch.setattr(task_manager, "_can_reach_group", AsyncMock(return_value=True))
    await _register_once(task_manager)

    @event.listens_for(task_manager.store.engine, "commit", once=True)
    def fail_commit(connection):
        raise RuntimeError("simulated failed commit")

    with pytest.raises(RuntimeError, match="simulated"):
        await task_manager.update_task_groups("once", [30])
    assert await task_manager.get_task_groups("once") == [20]
    assert (await task_manager.get_task_metadata("once")).target_id == "20"


async def test_system_metadata_does_not_restrict_multi_group_tasks(task_manager):
    await task_manager.register_task(
        job_id="builtin", name="multi", handler_module="plugins.clockwork.task_handlers",
        handler_function="nrc_merchant_alert", trigger_type="interval", trigger_args={"minutes": 5}, group_ids=[1],
        metadata={"owner_user_id": "system", "target_type": "group", "target_id": "1", "prompt": "", "created_from": "system"},
    )
    assert await task_manager.update_task_groups("builtin", [20, 30])
    assert await task_manager.get_task_groups("builtin") == [20, 30]
    assert await task_manager.update_task_groups("builtin", [])


async def test_scheduled_and_manual_runs_share_a_database_claim(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'race.db'}"
    first, second = [make_manager(DummyScheduler(), create_engine(url)) for _ in range(2)]
    TaskConfig.metadata.create_all(first.store.engine)
    for manager in (first, second):
        manager.set_job_func(services.task_executor(manager).execute)
    await _register_once(first)
    entered, release = asyncio.Event(), asyncio.Event()

    async def run(**kwargs):
        entered.set()
        await release.wait()
        return TaskRunResult(messages_sent=1, groups_sent=[20])

    handler = AsyncMock(side_effect=run)
    monkeypatch.setattr(HandlerDispatcher, "_load_handler", lambda *_: handler)
    async with asyncio.timeout(5), asyncio.TaskGroup() as jobs:
        scheduled = jobs.create_task(first.schedule.scheduler.jobs["once"]["func"]("once"))
        await entered.wait()
        assert (await second.run_task_now("once")).status == "busy"
        assert not await second.update_task_groups("once", [30])
        assert not await second.delete_task("once")
        release.set()
    assert scheduled.result().status == "success"
    assert (await second.get_task_metadata("once")).archived
    assert (await second.get_task("once")).success_runs == 1
    assert (await second.run_task_now("once")).status == "skipped"
    handler.assert_awaited_once()
    first.store.engine.dispose()
    second.store.engine.dispose()


@pytest.mark.parametrize("outcome", ["skipped", "failed", "timeout", "raised"])
async def test_manual_run_propagates_actual_result(task_manager, monkeypatch, outcome):
    await _register_once(task_manager)
    executor = services.task_executor(task_manager)
    task_manager.set_job_func(executor.execute)
    handler = AsyncMock(return_value=TaskRunResult(status="failed"))
    if outcome == "skipped":
        await task_manager.disable_task("once")
    elif outcome in ("timeout", "raised"):
        handler.side_effect = TimeoutError() if outcome == "timeout" else ValueError("internal")
    monkeypatch.setattr(executor.dispatch, "_load_handler", lambda *_: handler)
    result = await task_manager.run_task_now("once")
    assert result.status == ("failed" if outcome == "raised" else outcome)
    history = await task_manager.get_execution_history("once")
    assert history[0].status == ("failed" if outcome == "raised" else outcome)
    assert not (await task_manager.get_task_metadata("once")).archived


async def test_frozen_clock_does_not_merge_scheduled_tasks(task_manager, load_tool_module, monkeypatch):
    tool = load_tool_module("scheduled_task")
    monkeypatch.setattr(tool, "time", types.SimpleNamespace(time=lambda: 123.0))
    monkeypatch.setattr(services.host(), "tasks", task_manager)
    for target in (20, 30):
        await tool.create_scheduled_task_record(
            name=str(target), prompt=f"to {target}", trigger_type="interval", trigger_args={"minutes": 5},
            target_type="group", target_id=target, context=AgentContext("10", conversation=ConversationRef("qq", "99", "private", "10")),
            created_from="tool", validate_target=False,
        )
    metadata = await task_manager.get_task_metadata_map()
    assert {(m.target_id, m.prompt) for m in metadata.values()} == {("20", "to 20"), ("30", "to 30")}
    assert len(task_manager.schedule.scheduler.jobs) == 2


@pytest.mark.parametrize("size", [20, 100])
async def test_task_list_is_batched_off_loop_and_keeps_system_tasks(tmp_path, size):
    engine = create_engine(f"sqlite:///{tmp_path / 'list.db'}")
    TaskConfig.metadata.create_all(engine)
    manager = make_manager(DummyScheduler(), engine)
    manager.set_job_func(services.task_executor(manager).execute)
    for i in range(size):
        await _register_once(manager, f"job_{i}")
    await manager.archive_task("job_1")
    await manager.register_task(
        job_id="system", name="system", handler_module="module", handler_function="func",
        trigger_type="interval", trigger_args={"minutes": 1}, group_ids=[2, 3],
    )
    sql_threads = []

    @event.listens_for(engine, "before_cursor_execute")
    def record(conn, cursor, statement, *args):
        sql_threads.append(threading.get_ident())

    rows = await manager.list_task_details()
    assert len(rows) == size
    assert len(sql_threads) <= 3 and threading.get_ident() not in sql_threads
    tasks = {task.job_id: (groups, metadata) for task, groups, metadata in rows}
    assert tasks["system"] == ([2, 3], None)
    assert tasks["job_2"][0] == [20] and "job_1" not in tasks
    assert len(await manager.list_task_details(keyword="job_", include_archived=True)) == size
    assert not await manager.list_task_details(keyword="missing")
    assert len(await manager.list_tasks(owner_user_id="10")) == size - 1
    sql_threads.clear()
    assert (await manager.list_task_details(job_id="job_1", include_archived=True))[0][2].archived
    assert len(sql_threads) <= 3 and threading.get_ident() not in sql_threads
    sql_threads.clear()
    assert len(await manager.list_task_details(keyword="system")) == 1
    assert len(sql_threads) <= 3 and threading.get_ident() not in sql_threads
    engine.dispose()


@pytest.mark.parametrize("outcome", ["timeout", "cancelled", "partial", "unknown"])
async def test_date_does_not_replay_after_uncertain_delivery(task_manager, monkeypatch, outcome):
    await _register_once(task_manager)
    executor = services.task_executor(task_manager)
    task_manager.set_job_func(executor.execute)

    async def deliver(job_id, claim_token, **kwargs):
        await task_manager.begin_agent_delivery(job_id, claim_token, "group", "20")
        if outcome == "timeout":
            raise TimeoutError
        if outcome == "cancelled":
            raise asyncio.CancelledError
        return TaskRunResult(status=outcome, messages_sent=int(outcome == "partial"))

    handler = AsyncMock(side_effect=deliver)
    monkeypatch.setattr(executor.dispatch, "_load_handler", lambda *_: handler)
    expected = "partial" if outcome == "partial" else "unknown"
    if outcome == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await executor.execute("once")
    else:
        assert (await executor.execute("once")).status == expected
    assert (await task_manager.get_execution_history("once"))[0].status == expected
    assert not (await task_manager.get_task("once")).enabled
    assert not (await task_manager.get_task_metadata("once")).archived
    assert "once" not in task_manager.schedule.scheduler.jobs
    assert (await task_manager.run_task_now("once")).status == "skipped"
    handler.assert_awaited_once()


async def test_unbound_legacy_task_refuses_to_guess_account(task_manager, monkeypatch):
    with pytest.raises(ValueError, match="必须绑定机器人账号"):
        await _register_once(task_manager, account="")
    assert await task_manager.get_task("once") is None
    await _register_once(task_manager)
    with Session(task_manager.store.engine) as session, session.begin():
        session.delete(session.get(task_models_module.ScheduledTaskAccount, "once"))
    assert not await task_manager.update_task_groups("once", [30])
    module = agent_task_handler_module
    monkeypatch.setattr(services.host(), "tasks", task_manager)
    monkeypatch.setattr(module, "resolve_qq_bot", lambda *_: pytest.fail("Unbound account lookup"))
    monkeypatch.setattr(module, "AcpRuntime", lambda: pytest.fail("Wrong account"))
    result = await services.task_executor(task_manager).execute("once")
    assert result.status == "failed"
    assert "未绑定机器人账号" in (await task_manager.get_execution_history("once"))[0].error_message


async def test_stale_runner_cannot_send_or_settle_and_uncertain_send_is_never_reclaimed(task_manager):
    await _register_once(task_manager)
    claim = task_models_module.TaskExecutionClaim

    def expire():
        with Session(task_manager.store.engine) as session, session.begin():
            session.get(claim, "once").expires_at = 0

    old = (await task_manager.claim_execution("once", 60)).token
    expire()
    current = (await task_manager.claim_execution("once", 60)).token
    assert old != current
    with pytest.raises(RuntimeError, match="执行权"):
        await task_manager.begin_agent_delivery("once", old, "group", "20")
    with pytest.raises(RuntimeError, match="执行权"):
        await task_manager.log_execution("once", "success", 1000, claim_token=old)
    await task_manager.begin_agent_delivery("once", current, "group", "20")
    expire()
    assert (await task_manager.claim_execution("once", 60)).status == "unknown"
    assert not await task_manager.get_execution_history("once")


async def test_manual_task_without_receipt_does_not_claim_configured_groups(task_manager, monkeypatch):
    await task_manager.register_task(
        job_id="legacy", name="legacy", handler_module="other_module", handler_function="legacy",
        trigger_type="interval", trigger_args={"minutes": 5}, group_ids=[20, 30],
    )
    executor = services.task_executor(task_manager)
    task_manager.set_job_func(executor.execute)
    monkeypatch.setattr(executor.dispatch, "_load_handler", lambda *_: AsyncMock(return_value=None))
    result = await task_manager.run_task_now("legacy")
    assert result.status == "unknown" and not result
    record = (await task_manager.get_execution_history("legacy"))[0]
    assert record.groups_sent is None and record.messages_sent == 0


async def test_builtin_counts_each_successful_send_and_reports_partial():
    from plugins.clockwork.task_handlers import _send_to_groups

    send = AsyncMock(side_effect=[1, 2, 3, RuntimeError("no receipt")])
    messages = [types.SimpleNamespace(send=send) for _ in range(2)]
    result = await _send_to_groups(messages, [30, 40])
    assert result.status == "partial" and result.messages_sent == 3
    assert result.groups_sent == [30, 40]
    assert [call.kwargs["target"].id for call in send.await_args_list] == ["30", "40", "30", "40"]


async def test_earth_now_cannot_report_success_for_empty_image(task_manager, monkeypatch):
    from plugins.clockwork import task_handlers

    response = types.SimpleNamespace(raise_for_status=lambda: None, aread=AsyncMock(return_value=b""))
    monkeypatch.setattr(task_handlers, "get_http_client", lambda _name: types.SimpleNamespace(get=AsyncMock(return_value=response)))
    await task_manager.register_task(
        job_id="earth_now", name="Earth", handler_module="plugins.clockwork.task_handlers",
        handler_function="earth_now", trigger_type="interval", trigger_args={"minutes": 5}, group_ids=[20],
    )
    task_manager.set_job_func(services.task_executor(task_manager).execute)
    result = await task_manager.run_task_now("earth_now")
    assert result.status == "failed" and result.messages_sent == 0


@pytest.mark.asyncio
async def test_new_year_midnight_policy_and_one_shot(task_manager, monkeypatch):
    from plugins.clockwork import new_year as ny
    from test.configuration import overrides

    clock = ny.PREPARE_AT - ny.timedelta(seconds=2)
    monkeypatch.setattr(ny, "now", lambda: clock)
    monkeypatch.setattr(task_manager, "_clock", lambda: clock.timestamp())
    monkeypatch.setattr(overrides(), "AGENT_WHITELIST_MODE", True)
    monkeypatch.setattr(overrides(), "AGENT_WHITELIST_GROUP_LIST", [11, 12, 13, 14])
    monkeypatch.setattr(overrides(), "AGENT_BLACKLIST_GROUP_LIST", ["12"])
    monkeypatch.setattr(ny, "Bot", types.SimpleNamespace)

    def bot(uid, groups):
        return types.SimpleNamespace(
            self_id=uid, get_group_list=AsyncMock(return_value=[types.SimpleNamespace(group_id=i) for i in groups])
        )

    bots = {"a": bot("1", [11, 12, 13]), "b": bot("2", [11, 14, 15])}
    monkeypatch.setattr(ny, "get_bots", lambda: bots)
    calls = []

    async def send(self, *, target, bot):
        calls.append((str(self), target.id, bot.self_id))
        if target.id == "13":
            raise TimeoutError

    monkeypatch.setattr(ny.UniMessage, "send", send)
    await ny.register(task_manager, task_manager.schedule.scheduler)
    await ny.register(task_manager, task_manager.schedule.scheduler)
    job = task_manager.schedule.scheduler.jobs[ny.JOB_ID]
    assert not await task_manager.update_task_groups(ny.JOB_ID, [99])
    assert not await task_manager.update_task_trigger(ny.JOB_ID, "cron", {})
    assert job["trigger"] == "date"
    assert job["trigger_args"]["run_date"] == "2027-01-01T00:00:00+08:00"
    executor = services.task_executor(task_manager)
    assert (await executor.execute(ny.JOB_ID)).status == "skipped"
    assert not calls
    clock = ny.PREPARE_AT
    await ny.prepare(task_manager)
    assert not calls
    bots["a"].get_group_list.assert_awaited_once()
    clock = ny.MIDNIGHT
    result = await executor.execute(ny.JOB_ID)
    assert result.status == "partial"
    bots["a"].get_group_list.assert_awaited_once()
    assert result.groups_sent == [11, 14]
    assert (await executor.execute(ny.JOB_ID)).status == "skipped"
    assert not await task_manager.enable_task(ny.JOB_ID)
    assert sorted(calls) == [("新年快乐", "11", "1"), ("新年快乐", "13", "1"), ("新年快乐", "14", "2")]
    clock += ny.timedelta(seconds=31)
    assert (await ny.broadcast(job_id=ny.JOB_ID)).status == "skipped"


@pytest.mark.asyncio
async def test_new_year_live_lookup_and_disabled_job(task_manager, monkeypatch):
    from plugins.clockwork import new_year as ny
    from test.configuration import overrides
    clock = ny.PREPARE_AT
    monkeypatch.setattr(ny, "now", lambda: clock)
    monkeypatch.setattr(task_manager, "_clock", lambda: clock.timestamp())
    monkeypatch.setattr(ny, "Bot", types.SimpleNamespace)
    monkeypatch.setattr(overrides(), "AGENT_WHITELIST_MODE", False)
    monkeypatch.setattr(overrides(), "AGENT_BLACKLIST_GROUP_LIST", [52])
    bot = types.SimpleNamespace(
        self_id="1", get_group_list=AsyncMock(return_value=[types.SimpleNamespace(group_id=i) for i in [51, 52, 51]])
    )
    monkeypatch.setattr(ny, "get_bots", lambda: {"1": bot})
    send = AsyncMock()
    monkeypatch.setattr(ny.UniMessage, "send", send)
    await ny.register(task_manager, task_manager.schedule.scheduler)
    assert await task_manager.disable_task(ny.JOB_ID)
    await ny.register(task_manager, task_manager.schedule.scheduler)
    await ny.prepare(task_manager)
    bot.get_group_list.assert_not_awaited()
    assert await task_manager.enable_task(ny.JOB_ID)
    clock = ny.MIDNIGHT
    result = await services.task_executor(task_manager).execute(ny.JOB_ID)
    assert result.groups_sent == [51] and result.status == "success"
    send.assert_awaited_once()
    assert not (await task_manager.get_task(ny.JOB_ID)).enabled


async def test_new_year_claim_persists_before_network_and_expired_start_is_inert(tmp_path, monkeypatch):
    from core.contracts.tasks import TaskClaim
    from plugins.clockwork import new_year as ny

    url = f"sqlite:///{tmp_path / 'greeting.db'}"
    first, restarted = [make_manager(DummyScheduler(), create_engine(url)) for _ in range(2)]
    TaskConfig.metadata.create_all(first.store.engine)
    clock = ny.PREPARE_AT
    monkeypatch.setattr(ny, "now", lambda: clock)
    for manager in (first, restarted):
        monkeypatch.setattr(manager, "_clock", lambda: clock.timestamp())
    try:
        await ny.register(first, first.schedule.scheduler)
        clock = ny.MIDNIGHT
        assert isinstance(await first.claim_execution(ny.JOB_ID, 10), TaskClaim)
        # Simulate a crash before receiving a platform acknowledgement.
        await restarted.restore()
        assert not (await restarted.get_task(ny.JOB_ID)).enabled
        assert (await restarted.claim_execution(ny.JOB_ID, 10)).status == "skipped"
        assert not await restarted.enable_task(ny.JOB_ID)
        clock += ny.timedelta(seconds=90)
        assert (await restarted.claim_execution(ny.JOB_ID, 10)).status == "skipped"
        assert await restarted.delete_task(ny.JOB_ID)
        await ny.register(restarted, restarted.schedule.scheduler)
        assert await restarted.get_task(ny.JOB_ID) is None
    finally:
        for manager in (first, restarted):
            manager.store.engine.dispose()
