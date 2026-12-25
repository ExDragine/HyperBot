"""Exercise the standalone diagnostic against real SDK stores, using synthetic data only."""
# ruff: noqa: S101

import json
import sqlite3

import pytest
from hyperbot import AccessContext, AdvancedHarness, AgentRun, Atlas, Identity, SQLiteStore
from hyperbot.atlas.advanced import step_file
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from scripts.atlas_diagnose import diagnose

TASK = "0123456789abcdef"


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [1, 3])
async def test_resume_trace_redacts_model_and_owner_data(tmp_path, limit):
    access = AccessContext(identity=Identity(realm_id="qq:private-bot", actor_id="private-user"), scope_id="private-user")
    attempts = []

    async def respond(messages, info):
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("private-failure")
        return ModelResponse(parts=[TextPart("private-output")])

    async def host(turn):
        if not attempts:
            await turn.reserve_effect("private-tool", {"arg": "private-argument"})
        return (await turn.run_agent(FunctionModel(respond), "private-input", instructions="test", deps=None)).output

    store = SQLiteStore(tmp_path)
    async with Atlas(
        storage=store, harness=host, authorize=lambda *_: True, verifier=lambda *_: True,
        advanced=AdvancedHarness(), request_limit=limit,
    ) as agent:
        await agent.submit(access, TASK, "private-goal", notify="none")
        await agent.submit(access, "abcdef0123456789", "private-other", notify="none")
        first = await agent.tick(access, TASK)
        assert first.status == "blocked", first
        path = tmp_path / "tasks.sqlite"
        report = diagnose(path, TASK)
        assert report["status"] == "blocked" and report["reason"] == "RuntimeError"
        assert report["step_file"] == step_file(store, access.owner, TASK).name
        assert report["receipts"] == {"uncertain": 1}
        assert "RuntimeError" in report["recent_runs"][0]["errors"]
        assert "private-" not in json.dumps(report)
        await agent.resume(access, TASK)
        last = await agent.tick(access, TASK)
        report = diagnose(path, TASK)
        assert report["status"] == last.status
        assert "private-" not in json.dumps(report)
        assert [event[1] for event in report["events"]][:3] == ["running", "blocked", "queued"]
        if limit == 1:
            assert report["status"] == "failed" and report["reason"] == "step budget"
            assert len(attempts) == len(report["recent_runs"]) == 1
        else:
            assert last.status == "completed", last
            assert [item["status"] for item in report["recent_runs"]] == ["failed", "completed"]
            assert len(attempts) == report["requests"] == 2


@pytest.mark.asyncio
async def test_large_work_log_is_retained_but_not_replayed_on_resume(tmp_path):
    access = AccessContext(identity=Identity(realm_id="qq:42", actor_id="7"), scope_id="private:7")
    prompts = []
    reads = []

    async def fetch_record() -> str:
        reads.append(1)
        return "测" * 330_000

    async def respond(messages, info):
        prompts.append(str(messages))
        if len(prompts) == 1:
            return ModelResponse(parts=[ToolCallPart("fetch_record", {})])
        if len(prompts) == 2:
            raise RuntimeError("synthetic interruption")
        if len(prompts) == 3:
            return ModelResponse(parts=[ToolCallPart("read_work_log", {"seq": 1, "unit": "bytes", "limit": 90})])
        return ModelResponse(parts=[TextPart("ok")])

    async def host(turn):
        result = await turn.run_agent(
            FunctionModel(respond), "test", instructions="test", deps=None, tools=[fetch_record],
        )
        return result.output

    for attempt in range(2):
        async with Atlas(
            storage=SQLiteStore(tmp_path), harness=host, authorize=lambda *_: True, verifier=lambda *_: True,
            advanced=AdvancedHarness(), request_limit=8,
        ) as agent:
            if not attempt:
                await agent.submit(access, TASK, "test", notify="none", run=AgentRun(origin="chat"))
                assert (await agent.tick(access, TASK)).status == "blocked"
            else:
                previous = await agent.get(access, TASK)
                await agent.resume(access, TASK, renewal_id="private-event", expected_revision=previous.revision)
                task = await agent.tick(access, TASK)
                assert task.status == "completed", task
        report = diagnose(tmp_path / "tasks.sqlite", TASK)
        assert report["round"] == attempt + 1 and "private-event" not in str(report)
        assert report["work_log"] == {
            "entries": 1, "content_chars": 330_000, "largest_entry_chars": 330_000, "incomplete": 0,
        }
        assert "测" not in json.dumps(report, ensure_ascii=False)
    assert len(reads) == 1 and len(prompts) == 4
    assert "测" not in prompts[2]
    assert "测" * 30 in prompts[3] and "测" * 31 not in prompts[3]


def test_missing_or_ambiguous_task_never_creates_or_upgrades_database(tmp_path):
    path = tmp_path / "tasks.sqlite"
    with pytest.raises(ValueError, match="任务库"):
        diagnose(path, TASK)
    assert not path.exists()
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE partitions(id TEXT PRIMARY KEY, body TEXT)")
    db.execute("PRAGMA user_version=1")
    data = json.dumps({"tasks": {TASK: {"task": {"status": "blocked", "reason": "private-content"}}}})
    db.execute("INSERT INTO partitions VALUES ('a', ?)", (data,))
    db.commit()
    report = diagnose(path, TASK)
    assert report["reason"] == "other" and report["recent_runs"] is None
    db.execute("INSERT INTO partitions VALUES ('b', ?)", (data,))
    db.commit()
    db.close()
    before = path.read_bytes()
    for key in (TASK, "f" * 16, "bad"):
        with pytest.raises(ValueError):
            diagnose(path, key)
    assert path.read_bytes() == before
