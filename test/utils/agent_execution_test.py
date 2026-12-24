# ruff: noqa: S101
"""Behavioral contracts for complete Agent turns and shared workspaces."""

import asyncio

import pytest
from pydantic_ai.exceptions import ModelTimeoutError

from utils.agents import execution
from utils.agents.execution import managed_agent_turn
from utils.agents.runtime import _agent_locks, run_serialized
from utils.configs import EnvConfig


def success():
    return {"response": {"messages": []}, "uni_messages": [], "should_reply": True}


@pytest.mark.asyncio
async def test_deadline_covers_queued_turn_and_releases_lock(monkeypatch):
    monkeypatch.setattr(EnvConfig, "AGENT_JOB_TIMEOUT_SECONDS", 0.03)
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def holder():
        entered.set()
        await release.wait()

    @managed_agent_turn
    async def turn(messages, user_id, user_name, group_id=None, progress_reporter=None):
        calls.append(user_id)
        return success()

    holding = asyncio.create_task(run_serialized("workspace:group-123", holder))
    await entered.wait()
    result = await turn([], "one", "One", group_id=123)
    assert result["status"] == "timeout"
    assert calls == []
    release.set()
    await holding
    result = await turn([], "one", "One", group_id=123)
    assert result["status"] == "success"
    assert not _agent_locks


@pytest.mark.asyncio
async def test_cancellation_cleans_running_work_and_allows_next_turn():
    entered = asyncio.Event()
    cleaned = asyncio.Event()

    @managed_agent_turn
    async def turn(messages, user_id, user_name, group_id=None, progress_reporter=None):
        try:
            entered.set()
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    task = asyncio.create_task(turn([], "one", "One"))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cleaned.is_set()
    assert not _agent_locks


@pytest.mark.asyncio
async def test_unbound_group_workspace_serializes_different_members():
    active = set()
    overlap = []

    @managed_agent_turn
    async def turn(messages, user_id, user_name, group_id=None, progress_reporter=None):
        if active:
            overlap.append(user_id)
        active.add(user_id)
        await asyncio.sleep(0)
        active.remove(user_id)
        return success()

    results = await asyncio.gather(*(turn([], str(i), "Member", group_id=123) for i in range(5)))
    assert not overlap
    assert len({result["run_id"] for result in results}) == 5
    assert all(result["status"] == "success" for result in results)
    assert not _agent_locks


@pytest.mark.asyncio
async def test_initialization_failure_is_reported_without_provider_secrets(monkeypatch):
    from utils.agents import cognitive

    def fail(**kwargs):
        raise ValueError("secret provider configuration")

    monkeypatch.setattr(cognitive, "build_document_spec", fail)
    agent = cognitive.ChatEngine()
    result = await agent.chat_agent([], "1", "One")
    assert result["status"] == "failed"
    assert result["error"] == "ValueError"
    assert "secret" not in str(result)
    assert result["uni_messages"] == []


@pytest.mark.asyncio
async def test_configuration_revision_rebuilds_model_dependent_components(monkeypatch):
    from utils.agents import cognitive

    builds = []

    def document():
        builds.append(cognitive.EnvConfig.REVISION)
        return {"name": "document-agent"}

    monkeypatch.setattr(cognitive, "build_document_spec", document)
    agent = cognitive.ChatEngine()
    await agent._prepare_components()
    await agent._prepare_components()
    assert len(builds) == 1
    monkeypatch.setattr(cognitive.EnvConfig, "REVISION", cognitive.EnvConfig.REVISION + 1)
    await agent._prepare_components()
    assert len(builds) == 2


@pytest.mark.asyncio
async def test_failure_returns_when_terminal_reporter_stalls(monkeypatch):
    monkeypatch.setattr(execution, "_TERMINAL_PROGRESS_TIMEOUT_SECONDS", 0.01)
    reporter_cleaned = asyncio.Event()

    async def stalled_reporter(event):
        try:
            await asyncio.Event().wait()
        finally:
            reporter_cleaned.set()

    @managed_agent_turn
    async def turn(messages, user_id, user_name, group_id=None, progress_reporter=None):
        raise ModelTimeoutError("test-model", "private provider response")

    result = await asyncio.wait_for(turn([], "one", "One", progress_reporter=stalled_reporter), 1)
    assert result["status"] == "timeout"
    assert reporter_cleaned.is_set()
    assert "private provider" not in str(result)
    assert not _agent_locks


@pytest.mark.asyncio
async def test_cancellation_does_not_wait_for_progress_transport():
    entered = asyncio.Event()

    async def stalled_reporter(event):
        await asyncio.Event().wait()

    @managed_agent_turn
    async def turn(messages, user_id, user_name, group_id=None, progress_reporter=None):
        entered.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(turn([], "one", "One", progress_reporter=stalled_reporter))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 1)
    assert not _agent_locks


def test_group_topic_limits():
    from pydantic import ValidationError

    from utils.configs import LimitConfig

    EnvConfig.reload({"config_version": 2, "limits": {"group_topic_concurrency": 2}})
    assert EnvConfig.GROUP_TOPIC_CONCURRENCY == 2
    EnvConfig.reload({"config_version": 2})
    assert EnvConfig.GROUP_TOPIC_CONCURRENCY == 4
    for value in (0, 17, True, 1.5):
        with pytest.raises(ValidationError):
            LimitConfig.model_validate({"group_topic_concurrency": value})


async def test_workspace_writer_waits_for_readers_and_cancellation_releases_slots():
    from utils.agents.runtime import run_bounded

    key = "workspace:group-123"
    release = asyncio.Event()
    order = []

    async def hold():
        order.append("read")
        await release.wait()

    async def mark(name):
        order.append(name)

    readers = [asyncio.create_task(run_bounded(key, hold, limit=2)) for _ in range(2)]
    await asyncio.sleep(0)
    waiting = asyncio.create_task(run_bounded(key, hold, limit=2))
    writer = asyncio.create_task(run_serialized(key, lambda: mark("write")))
    later = asyncio.create_task(run_bounded(key, lambda: mark("later"), limit=2))
    await asyncio.sleep(0)
    waiting.cancel()
    readers[0].cancel()
    for task in (waiting, readers[0]):
        with pytest.raises(asyncio.CancelledError):
            await task
    assert order == ["read", "read"]
    release.set()
    await asyncio.wait_for(asyncio.gather(readers[1], writer, later), 2)
    assert order == ["read", "read", "write", "later"]
    assert not _agent_locks


async def test_group_notebook_rejects_stale_writes_across_independent_mounts(tmp_path):
    from pydantic_ai_harness.memory import MemoryConflictError

    from utils.agents.harness_workspace import HarnessWorkspace

    scope = "a" * 64
    stores = [HarnessWorkspace.group_memory_store(tmp_path, scope) for _ in range(2)]
    path = "main/MEMORY.md"
    await stores[0].write(path, "original", expected_version=None)
    note = await stores[1].read(path, max_chars=100)
    assert note is not None
    results = await asyncio.gather(
        *(store.write(path, f"update-{i}", expected_version=note.version) for i, store in enumerate(stores)),
        return_exceptions=True,
    )
    assert sum(isinstance(result, MemoryConflictError) for result in results) == 1
    winner = next(i for i, result in enumerate(results) if not isinstance(result, BaseException))
    final = await stores[0].read(path, max_chars=100)
    assert final and final.content == f"update-{winner}"
    await HarnessWorkspace.clear_group_memory(tmp_path, scope)
    assert not (tmp_path / "notebooks" / scope).exists()
    assert not _agent_locks


async def test_group_notebook_cleanup_waits_for_cancelled_write(tmp_path, monkeypatch):
    import threading

    from utils.agents import harness_workspace as fs

    scope = "b" * 64
    store = fs.HarnessWorkspace.group_memory_store(tmp_path, scope)
    entered, release = threading.Event(), threading.Event()
    replace = fs.os.replace

    def pause(source, target):
        if target.name == "SOUL.md":
            entered.set()
            assert release.wait(5)
        replace(source, target)

    monkeypatch.setattr(fs.os, "replace", pause)
    write = asyncio.create_task(store.write("main/MEMORY.md", "pending", expected_version=None))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        write.cancel()
        clear = asyncio.create_task(fs.HarnessWorkspace.clear_group_memory(tmp_path, scope))
        await asyncio.sleep(0)
        assert not write.done() and not clear.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await write
    await asyncio.wait_for(clear, 3)
    assert not (tmp_path / "notebooks" / scope).exists()
    assert not _agent_locks
