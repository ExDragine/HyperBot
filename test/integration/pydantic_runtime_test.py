# ruff: noqa: S101
"""Run the gateway with the real Pydantic AI package, without network or QQ writes."""

import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.usefixtures("offline_agent_eval")
def test_pydantic_runtime_boundaries(tmp_path):
    (tmp_path / "env.toml").write_text(
        'config_version=2\n[agent]\nruntime="pydantic_ai"\n[models]\nadvanced_model="contract-model"\n',
        encoding="utf-8",
    )
    script = r'''
import asyncio
import re
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, sys.argv[1])

from pydantic_ai.workspaces import WorkspaceReadOnlyError
from utils.tool_registry import ToolContext, tool
from test.integration.scripted_model import answer, scripted_model, pai
from utils.agents import cognitive
from utils.agents.runtime_gateway import AgentRuntimeRequest, HyperBotRuntime
from utils.agents.subagents import document
from utils.agents.harness_workspace import HarnessWorkspace
from utils.agents.private_turn import PrivateRun, private_run
from utils.configs import EnvConfig
from utils.providers.web_search import WebSearch

calls, events, writes = [], [], []

def observe(names, parts):
    calls.append((names, parts))

def call(name, identity, **args):
    return {"name": name, "id": identity, "args": args}

@tool
async def guarded_write(runtime: ToolContext) -> str:
    """Record trusted identity instead of sending a message."""
    writes.append((runtime.context.user_id, runtime.context.group_member_role, runtime.tool_call_id))
    return "done"

@tool
async def set_group_name(new_group_name: str) -> str:
    """A gated operation."""
    writes.append(new_group_name)
    return "changed"

@tool
async def search_messages() -> str:
    """A read-only query returning a rate limit."""
    raise TimeoutError("429 confidential provider detail")

started = asyncio.Event()

@tool
async def pending():
    """Wait for cancellation."""
    started.set()
    await asyncio.Event().wait()

@tool
async def uncertain_write():
    """A receipt was lost after executing a write."""
    writes.append("uncertain")
    raise TimeoutError("private receipt")

async def no_capture(_):
    return set()

async def report(event):
    events.append(event.type)

async def main():
    cognitive.detect_browser_capture_intent = no_capture
    cognitive.native_web_search_support = lambda *_: (True, "offline")
    cognitive.native_web_search_middleware = lambda *a, **kw: WebSearch()
    cognitive.agent_tools = SimpleNamespace(direct_tools=[guarded_write], skill_tools=[set_group_name], restricted_tools=[])
    child = scripted_model(observe=observe, responses=[
        answer("", tool_calls=[call("read_file", "read", path="/note.txt")]), answer("document result"),
    ])
    document.create_agent_model = lambda **kw: child
    runtime = HyperBotRuntime()
    directory = Path("cache/sandbox/workspaces/dm-123")
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "note.txt").write_text("sample-note")
    (directory / "numbers.json").write_text("[12,30]")
    soul = Path("cache/sandbox/memory/dm-123/SOUL.md")
    soul.parent.mkdir(parents=True, exist_ok=True)
    soul.write_text("remember-this")
    async def run(*answers, prompt="question", user_id="123", **options):
        calls.clear()
        events.clear()
        model = scripted_model(observe=observe, responses=list(answers))
        cognitive.create_agent_model = lambda **kw: model
        result = await runtime.run(AgentRuntimeRequest(
            prompt=prompt, user_id=user_id, group_member_role="member", **options,
        ), progress_reporter=report)
        assert result["status"] in ("success", "silent"), result
        return result

    result = await run(answer("", tool_calls=[
        call("skip_reply", "skip", reason="not_addressed"), call("guarded_write", "late"),
    ]), allow_silent_reply=True)
    assert result["status"] == "silent" and not result["artifacts"]
    assert not writes and len(calls) == 1 and events[-1] == "done", (writes, events)

    result = await run(
        answer("", tool_calls=[call("set_group_name", "guess", new_group_name="forbidden")]),
        answer("checking", tool_calls=[call("guarded_write", "allowed", runtime={"user_id":"spoof"})]),
        answer("ok"),
    )
    assert "set_group_name" not in calls[0][0] and "skip_reply" not in calls[0][0]
    assert "web_search" in calls[0][0] and any("remember-this" in str(m.content) for m in calls[0][1])
    assert writes == [("123", "member", "allowed")], writes
    assert "assistant_preamble" in events and "tool_result" in events

    await run(answer("", tool_calls=[
        call("load_capability", "load", id="qq-group"),
        call("set_group_name", "premature", new_group_name="too early"),
    ]), answer("check permissions"))
    assert writes == [("123", "member", "allowed")], writes
    assert "set_group_name" in calls[-1][0]

    await run(answer("", tool_calls=[call("read_file", "read-skill", path="/skills/qq-group/SKILL.md")]),
              answer("loaded"))
    assert "set_group_name" not in calls[0][0] and "set_group_name" in calls[1][0]
    await run(answer("pinned"), pinned_skills=("qq-group",))
    assert "set_group_name" in calls[0][0]

    result = await run(answer("", tool_calls=[
        call("delegate_task", "delegate", task="read note", agent_name="document-agent"),
    ]), answer("finished"))
    assert len(calls) == 4, calls
    assert calls[1][0] == {"ask_parent", "read_file", "list_directory", "search_files", "find_files"}, calls[1][0]
    assert "sample-note" in str(calls[2][1][-1].content) and "document result" in str(calls[3][1][-1].content)
    assert "subagent_start" in events and "subagent_done" in events
    assert result["usage"]["model_calls"] == 4, result["usage"]
    assert result["usage"]["tool_calls"] == 2, result["usage"]

    result = await run(
        answer("", tool_calls=[call("write_memory", "save", content="stable-preference")]),
        answer("", tool_calls=[call("add_task", "plan", content="turn-only-task")]),
        answer("", tool_calls=[call("read_plan", "review")]),
        answer("finished"),
    )
    assert {"write_file", "write_memory", "read_plan", "load_capability", "delegate_task"} <= calls[0][0]
    assert not ({"execute", "task", "write_todos", "ls", "grep", "glob"} & calls[0][0])
    assert "stable-preference" in soul.read_text() and "remember-this" in soul.read_text()
    assert any("turn-only-task" in str(msg) for msg in calls[-1][1] if isinstance(msg, pai.ToolReturnPart))
    assert result["usage"]["tool_calls"] == 3, result["usage"]
    private = PrivateRun("123", hints="private-only-preference")
    with private_run.set(private):
        await run(
            answer("", tool_calls=[call("add_task", "plan-private", content="read note")]),
            answer("", tool_calls=[call("read_file", "read-private", path="/note.txt")]),
            answer("result"),
        )
    assert private.unfinished and private.attempted
    assert "sample-note" in str(private.observations), private.observations
    assert "private-only-preference" in str(calls[0][1])
    await run(answer("new turn"))
    assert "private-only-preference" not in str(calls[0][1])
    from plugins.agent.private_tasks import create_agent, identity
    access = identity("42", "123")
    normal_tools = calls[0][0]
    assert "ask_user" not in normal_tools
    child_responses = [answer("independent finding")]
    checker = scripted_model(observe=observe, responses=child_responses)
    async def host(harness):
        from pydantic_ai import Tool
        async def private_task_status() -> str:
            return "owner-verified"
        private = PrivateRun("123", harness=harness, tools=(Tool(private_task_status),))
        with private_run.set(private):
            if not harness.task.answers:
                result = await run(
                    answer("", tool_calls=[call("ask_user", "check", questions=[{"id": "focus", "question": "Which aspect?"}])]),
                    answer("", tool_calls=[call("ask_user", "ask", questions=[{"id": "focus", "question": "Which aspect?"}])]),
                )
                assert "尚未向用户提问" in str(calls[-1][1])
                assert result["status"] == "silent" and not result["artifacts"], result
                return None
            runtime._get_cognitive().document_subagent["model"] = checker
            result = await run(
                answer("", tool_calls=[call("delegate_task", "child", agent_name="critic", task="cross-check")]),
                answer("", tool_calls=[call("run_code", "math", code="(await sandbox_status()) + str(sum(await sandbox_read(path='/numbers.json', as_json=True)))")]),
                answer("checked"),
            )
            assert any("owner-verified42" in str(x) for x in calls[-1][1]), str(calls[-1][1])[-1200:]
            assert any(row.startswith("read_file ") and "30" in row for row in private.observations), private.observations
            assert "sandbox_read" not in calls[0][0]
            assert normal_tools <= calls[0][0] and "ask_user" in calls[0][0]
            assert {"run_code","run_workflow","list_peers","advisor","search_work_log"} <= calls[0][0]
            assert not {"run_code","run_workflow","list_peers","advisor","search_work_log"} & normal_tools
            assert calls[1][0] == {"ask_parent"} and "independent finding" in str(calls[2][1])
            return result["response"]["messages"][-1].text
    async with create_agent(None, lambda *_: True, host, lambda _: True) as agent:
        await agent.submit(access, "check", "check")
        waiting = await agent.tick(access, "check")
        assert waiting.status == "waiting" and waiting.questions[0].id == "focus", waiting
        await agent.answer(access, "check", {"focus": "accuracy"})
        task = await agent.tick(access, "check")
        assert task.result == "checked" and task.history[0]["member"] == "critic", (task, [c[0] for c in calls])

    def supply_baseline(messages, info):
        question = re.search(r'<pyai:data kind="subagents.task_question" task_id="([a-f0-9]+)"', str(messages))
        assert question and "缺少核对基准" in str(messages), str(messages)[-1500:]
        assert "sample-note" in str(messages)
        return answer("", tool_calls=[call("answer_task", "supplement", task_id=question[1], answer="依据 sample-note")])

    def finish_check(messages, info):
        return answer("核对完成" if "基准吻合" in str(messages) else "等待结果")

    async def resolve_gap(harness):
        child = scripted_model(observe=observe, responses=[
            answer("", tool_calls=[call("ask_parent", "gap", question="缺少核对基准，请补充。")]), answer("基准吻合"),
        ])
        runtime._get_cognitive().document_subagent["model"] = child
        private = PrivateRun("123", harness=harness)
        with private_run.set(private):
            result = await run(
                answer("", tool_calls=[call("delegate_task", "initial", agent_name="critic", task="核对基准")]),
                answer("", tool_calls=[call("read_file", "lookup", path="/note.txt")]),
                supply_baseline, finish_check, finish_check,
                prompt="核对附件 note.txt 的基准",
            )
        assert not harness.questions and not harness.pending and not harness.task.answers
        members = [parts for names, parts in calls if names == {"ask_parent"}]
        assert len(members) == 2 and "只向主代理汇报" in str(members[0]), [c[0] for c in calls]
        assert "核对基准" in str(members[1]) and "依据 sample-note" in str(members[1])
        assert "note.txt" not in str(members[1]) and "缺少核对基准" in str(calls[2][1])
        assert "基准吻合" in str(calls[-1][1]) and private.tool_names == ["read_file"], private.tool_names
        assert events.count("subagent_start") == events.count("subagent_done") == 1
        # The child question uses its own budget. Only three tools run in the parent.
        assert result["usage"]["tool_calls"] == 4, result["usage"]
        return result["response"]["messages"][-1].text

    async with create_agent(None, lambda *_: True, resolve_gap, lambda _: True) as agent:
        await agent.submit(access, "gap", "核对附件")
        task = await agent.tick(access, "gap")
        assert task.status == "completed" and task.result == "核对完成", task
        assert not task.answers and not task.questions and len(task.history) == 1
        assert task.history[0]["summary"] == "基准吻合", task.history
        assert (await agent.trace(access,"gap"))["harness_usage"]["tools"] == 3

    async def interleaved_documents(harness):
        child = scripted_model(observe=observe, responses=[
            answer("", tool_calls=[call("read_file", "read-original", path="/note.txt")]),
            answer("", tool_calls=[call("ask_parent", "need-ref", question="比较目标是什么？")]),
            answer("独立参考值 73"),
            answer("文档比对完成"),
        ])
        runtime._get_cognitive().document_subagent["model"] = child
        private = PrivateRun("123", harness=harness, scopes=frozenset({"workspace", "team"}))

        def respond(messages, info):
            text = str(messages)
            assert "独立参考值 73" in text and "比较目标是什么" in text
            assert "answer_task or cancel it" in text, text[-630:]
            question = re.search(r'<pyai:data kind="subagents.task_question" task_id="([a-f0-9]+)"', text)
            return answer("", tool_calls=[call("answer_task", "ref", task_id=question[1], answer="目标为 73")])

        def finish(messages, info):
            return answer("已复核" if "文档比对完成" in str(messages) else "等待文档")

        with private_run.set(private):
            result = await run(
                answer("", tool_calls=[call("delegate_task", "doc1", agent_name="document-agent", task="原始材料")]),
                answer("", tool_calls=[call("delegate_task", "doc2", agent_name="document-agent", task="独立材料")]),
                answer("提前结束"), respond, finish, finish,
            )
        children = [(names, str(parts)) for names, parts in calls if "ask_parent" in names]
        assert len(children) == 4, [names for names, parts in calls]
        assert all(names == {"ask_parent","read_file","list_directory","search_files","find_files"} for names, _ in children)
        assert "独立材料" in children[2][1] and "sample-note" not in children[2][1]
        assert "原始材料" in children[3][1] and "独立材料" not in children[3][1]
        assert "目标为 73" in children[3][1] and "sample-note" in children[3][1]
        assert private.tool_names == ["delegate_task", "delegate_task"]
        assert private.observations == ["delegate_task 文档比对完成", "delegate_task 独立参考值 73"], private.observations
        assert events.count("subagent_start") == events.count("subagent_done") == 2
        return result["response"]["messages"][-1].text

    async with create_agent(None, lambda *_: True, interleaved_documents, lambda _: True) as agent:
        await agent.submit(access, "docs", "比对文档")
        task = await agent.tick(access, "docs")
        assert task.status == "completed" and task.result == "已复核", task
        assert {entry["summary"] for entry in task.history} == {"文档比对完成", "独立参考值 73"}

    from hyperbot import SQLiteStore

    async def user_gap(harness):
        private = PrivateRun("123", harness=harness)
        if harness.task.answers and harness.task.id == "changed":
            private.scopes = frozenset({"team", "workspace"})
        with private_run.set(private):
            if not harness.task.answers:
                runtime._get_cognitive().document_subagent["model"] = scripted_model(
                    observe=observe,
                    responses=[
                        answer("", tool_calls=[call("read_file", "before", path="/note.txt")]),
                        answer("", tool_calls=[call("ask_parent", "need-unit", question="用户选择哪个单位？")]),
                    ],
                )
                question = {"id": "unit", "question": "要使用哪种单位？"}
                result = await run(
                    answer(
                        "",
                        tool_calls=[call("delegate_task", "reader", agent_name="document-agent", task="核对文档单位")],
                    ),
                    answer("", tool_calls=[call("ask_user", "review-unit", questions=[question])]),
                    answer("", tool_calls=[call("ask_user", "get-unit", questions=[question])]),
                )
                assert result["status"] == "silent" and "尚未向用户提问" in str(calls[-1][1])
                return None

            def supply_unit(messages, info):
                text = str(messages)
                question = re.search(r'<pyai:data kind="subagents.task_question" task_id="([a-f0-9]+)"', text)
                assert question and "用户选择哪个单位" in text and "千克" in text, text[-1000:]
                return answer(
                    "", tool_calls=[call("answer_task", "supply-unit", task_id=question[1], answer="采用千克")]
                )

            runtime._get_cognitive().document_subagent["model"] = scripted_model(
                observe=observe,
                responses=[
                    answer("单位已核对"),
                ],
            )
            result = await run(supply_unit, answer("完成核对"))
            assert len(calls) == 3 and "ask_parent" in calls[1][0], [c[0] for c in calls]
            text = str(calls[1][1])
            assert "核对文档单位" in text and "采用千克" in text and "sample-note" in text, text[-1300:]
            assert "write_file" not in calls[1][0] and "ask_user" not in calls[1][0]
            assert "单位已核对" in str(calls[2][1])
            assert private.observations == ["delegate_task 单位已核对"], private.observations
            assert events.count("subagent_start") == 1
            return result["response"]["messages"][-1].text

    for job in ("unit", "changed"):
        store = Path("mds-db")
        async with SQLiteStore(store) as db, create_agent(None, lambda *_: True, user_gap, lambda _: True) as agent:
            await agent.submit(access, job, "核对单位")
            task = await agent.tick(access, job)
            assert task.status == "waiting" and not task.history, task
            await agent.save_waiting(access, job, db)
        (directory / "note.txt").write_text("changed-after-question")
        async with SQLiteStore(store) as db, create_agent(db, lambda *_: True, user_gap, lambda _: True) as agent:
            await agent.answer(access, job, {"unit": "千克"})
            task = await agent.tick(access, job)
            if job == "changed":
                assert task.status == "blocked" and not calls and not task.history, task
            else:
                assert task.status == "completed" and task.result == "完成核对", task
                assert len(task.history) == 1 and task.history[0]["summary"] == "单位已核对", task.history
        (directory / "note.txt").write_text("sample-note")

    async def approve_write(harness):
        data = PrivateRun("123", harness=harness, scopes=frozenset({"workspace"}))
        with private_run.set(data):
            if harness.task.answers:
                result = await run(answer("verified"))
                assert any(isinstance(p, pai.ToolReturnPart) and p.tool_name=="write_file" for p in calls[0][1]), calls[0]
            else:
                result = await run(answer("", tool_calls=[call("write_file", "write-new", path="/controlled.txt", content="confirmed")]))
            assert "guarded_write" not in calls[0][0]
            return None if harness.questions else result["response"]["messages"][-1].text
    import time
    from hyperbot import AgentRun
    async with create_agent(None, lambda *_: True, approve_write, lambda _: True) as agent:
        await agent.submit(access, "change", "write controlled.txt", delegated=True,
                           run=AgentRun(origin="background", scopes=["workspace"]), deadline=time.time() + 300)
        waiting = await agent.tick(access, "change")
        assert waiting.status == "waiting" and not (directory / "controlled.txt").exists(), waiting
        assert "controlled.txt" in waiting.questions[0].question
        await agent.answer(access, "change", {waiting.questions[0].id: "批准"})
        completed = await agent.tick(access, "change")
        assert completed.status == "completed", completed
        assert (directory / "controlled.txt").read_text()=="confirmed"
        assert next(iter((await agent.trace(access,"change"))["receipts"].values()))["status"]=="succeeded"
    async def invalid_write(harness):
        with private_run.set(PrivateRun("123", harness=harness)):
            if not harness.task.answers:
                await run(answer("", tool_calls=[call("guarded_write", "bad-input", unexpected=1)]))
                return None
            await run(answer("invalid input"))
            assert "工具参数不合法" in str(calls[0][1])
            return "invalid input"

    prior = list(writes)
    async with create_agent(None, lambda *_: True, invalid_write, lambda _: True) as agent:
        await agent.submit(access, "invalid", "try invalid arguments")
        waiting = await agent.tick(access, "invalid")
        assert waiting.status == "waiting", waiting
        await agent.answer(access, "invalid", {waiting.questions[0].id: "批准"})
        completed = await agent.tick(access, "invalid")
        assert completed.status == "completed" and writes == prior, completed
        receipts = (await agent.trace(access, "invalid"))["receipts"]
        assert [r["status"] for r in receipts.values()] == ["failed"], receipts

    async def limited_read(harness):
        data = PrivateRun("123", harness=harness)
        with private_run.set(data):
            await run(answer("", tool_calls=[call("search_messages","quota")]), answer("partial"),
                      tool_overrides=(search_messages,))
        assert "限流" in str(calls[1][1]) and "confidential provider" not in str(calls[1][1]), calls[-1]
        assert data.attempted and not data.observations and not data.tool_names
        return "partial"

    async with create_agent(None, lambda *_: True, limited_read, lambda _: True) as agent:
        await agent.submit(access,"limited","read")
        task = await agent.tick(access,"limited")
        assert task.status=="completed", task
        log = (await agent.storage.apply("tasks",access.owner))["tasks"]["limited"]["work_log"]
        assert [x["outcome"] for x in log if x["tool_name"]=="search_messages"]==["failed"], log
        assert "confidential provider" not in str(log)

    # Real memory adapter + Atlas. A recovered query has one receipt, but every attempt is charged.
    from tools import memory
    from unittest.mock import AsyncMock, patch

    async def memory_run(harness):
        data = PrivateRun("123", harness=harness)
        lookup = AsyncMock(side_effect=[TimeoutError("secret backend"), ConnectionResetError(), []])
        with private_run.set(data), patch.object(memory.message_db, "search_messages", lookup):
            result = await run(answer("", tool_calls=[call("search_messages","recovered")]), answer("done"),
                               tool_overrides=(memory.search_messages,))
        assert lookup.await_count == 3 and len(calls) == 2, (lookup.await_count, calls)
        assert result["usage"]["tool_calls"] == 3 and result["usage"]["tool_errors"] == 2, result
        assert data.observations == ["search_messages 未找到匹配的聊天记录。"], data.observations
        assert "secret backend" not in str(calls)
        return "done"

    async with create_agent(None, lambda *_: True, memory_run, lambda _: True) as agent:
        await agent.submit(access, "recover", "read")
        task = await agent.tick(access, "recover")
        assert task.status == "completed", task
        row = (await agent.storage.apply("tasks", access.owner))["tasks"]["recover"]
        assert row["harness_usage"]["tools"] == 3, row
        log = [x for x in row["work_log"] if x["tool_name"] == "search_messages"]
        assert [x["outcome"] for x in log] == ["success"], log

    async def page_run(harness):
        from pydantic_ai import Tool
        from plugins.agent.private_execution import PrivateExecution

        execution = object.__new__(PrivateExecution)
        page = Tool(execution.fetch_page, sequential=True)
        data = PrivateRun("123", harness=harness, tools=(page,), managed=frozenset({"fetch_page"}))
        fetch = AsyncMock(side_effect=[TimeoutError("private exception"), "public response"])
        with private_run.set(data), patch("plugins.agent.private_execution.read_public", fetch):
            result = await run(answer("", tool_calls=[call("fetch_page","page",url="https://example.org/")]),
                               answer("done"))
        assert fetch.await_count == result["usage"]["tool_calls"] == 2, result
        assert data.tool_names == ["fetch_page"] and "public response" in data.observations[0]
        assert not data.failed_web_read and "private exception" not in str(calls)
        return "done"

    async with create_agent(None, lambda *_: True, page_run, lambda _: True) as agent:
        await agent.submit(access, "page", "read")
        task = await agent.tick(access, "page")
        assert task.status == "completed", task

    async def refused_read(harness):
        data = PrivateRun("123", harness=harness)
        with private_run.set(data):
            result = await run(answer("", tool_calls=[call("search_messages", "invalid-date", start_date="bad")]),
                               answer("no evidence"), tool_overrides=(memory.search_messages,))
        part, = [p for p in calls[1][1] if isinstance(p, pai.ToolReturnPart)]
        assert part.outcome == "failed" and "日期格式错误" in part.content, part
        assert result["usage"]["tool_errors"] == 1 and not data.observations
        return "no evidence"

    async with create_agent(None, lambda *_: True, refused_read, lambda _: True) as agent:
        await agent.submit(access, "refusal", "read")
        task = await agent.tick(access, "refusal")
        assert task.status == "completed", task
        row = (await agent.storage.apply("tasks", access.owner))["tasks"]["refusal"]
        assert [x["outcome"] for x in row["work_log"] if x["tool_name"] == "search_messages"] == ["failed"]

    # Schema correction uses Pydantic AI retry metadata. Invalid writes must never enter the function.
    old = list(writes)
    await run(*(answer("", tool_calls=[call("guarded_write", f"bad-{i}", unexpected="raw-value")])
                for i in range(3)), answer("give up"))
    parts = [p for p in calls[-1][1] if isinstance(p, pai.ToolReturnPart)]
    assert [p.outcome for p in parts] == ["retried", "retried", "failed"], parts
    assert [p.retry.attempt for p in parts[:2]] == [1, 2]
    assert all("raw-value" not in str(p.content) for p in parts) and writes == old
    await run(answer("", tool_calls=[call("guarded_write", "bad", bad=True)]),
              answer("", tool_calls=[call("guarded_write", "fixed")]), answer("done"))
    assert writes == [*old, ("123", "member", "fixed")], writes
    writes[:] = old

    from hyperbot import GroupAgent, GroupContext, GroupMessage, GroupProfile, AdvancedHarness
    from plugins.agent.group_channel import identity as group_identity
    from utils.agents.group_turn import GroupRun, group_run
    room = group_identity("42", 456, "123")
    async with GroupAgent(authorize=lambda *_: True) as groups:
        # A cold ordinary group question must not even construct the document model or a task plan.
        from unittest.mock import patch
        from utils.agents import pydantic_runtime as pai_runtime

        original_runtime = runtime
        runtime = HyperBotRuntime()
        qa = GroupMessage(id="qa", text="群公告怎么写？", addressed=True)
        qa_topic = await groups.begin(room, qa, await groups.route(room, qa))
        with patch.object(cognitive, "build_document_spec", side_effect=AssertionError("unexpected document")), \
             patch.object(pai_runtime, "InMemoryPlanStore", side_effect=AssertionError("unexpected plan")), \
             group_run.set(GroupRun("123", 456, GroupContext(await groups.state(room), qa_topic.id, current=qa))):
            result = await run(answer("给出时间和地点。"), group_id=456, prompt=qa.text)
        assert len(calls) == result["usage"]["model_calls"] == 1
        names, parts = calls[0]
        assert {"load_capability", "read_file", "web_search"} <= names, names
        assert not {"add_task", "write_plan", "read_plan", "delegate_task", "answer_task", "run_code", "run_workflow",
                    "advisor", "ask_user", "guarded_write", "set_group_name", "write_file", "read_memory",
                    "search_group_memory", "write_memory", "private_task_status"} & names, names
        assert "一到三句" in str(parts) and str(parts).count(qa.text) == 1 and "stable-preference" not in str(parts)
        # A real QQ account supplies the trusted room mount. No sharing via attachment paths.
        from plugins.agent.group_channel import GroupAccount, withdraw
        async def group_answer(bot, gid, actor, *answers):
            account = GroupAccount(bot, gid, actor)
            async with account.store:
                agent = account.agent
                access = account.access
                question = GroupMessage(id="qa-"+actor, text="test", addressed=True)
                t = await agent.begin(access, question, await agent.route(access, question))
                cap = await agent.session(access, t.id, current=question)
                with group_run.set(GroupRun(actor, gid, cap, memory_store=account.memory_store)):
                    await run(*answers, group_id=gid, user_id=actor)
            return calls[0]

        names, parts = await group_answer("42", 456, "123",
            answer("", tool_calls=[call("write_memory", "group-save", content="group-brief-style")]),
            answer("saved"))
        assert {"read_memory", "write_memory", "search_memory"} <= names, names
        assert "write_file" not in names and "stable-preference" not in str(parts)
        assert "group-brief-style" not in soul.read_text()
        assert not Path("cache/sandbox/memory/group-456/SOUL.md").read_text()
        for bot, gid, visible in [("42",456,True), ("43",456,False), ("42",457,False)]:
            _, parts = await group_answer(bot, gid, "124", answer("read"))
            assert ("group-brief-style" in str(parts)) == visible, parts
        await run(answer("private"))
        assert "group-brief-style" not in str(calls[0][1])
        assert "stable-preference" in str(calls[0][1])
        # A credential cannot enter the shared notebook. Disabling the scope also
        # prevents injection of existing notes even if workspace reads remain enabled.
        await group_answer("42", 456, "126",
            answer("", tool_calls=[call("write_memory", "unsafe", content="password: example-test-value")]),
            answer("declined"))
        notebook = Path("cache/hyperbot/groups/notebooks") / room.scope / "SOUL.md"
        assert "group-brief-style" in notebook.read_text() and "example-test-value" not in notebook.read_text()
        admin = GroupAccount("42", 456, "123", "admin")
        async with admin.store:
            await admin.agent.configure(admin.access, GroupProfile(scopes=["workspace"]))
        names, parts = await group_answer("42", 456, "127", answer("limited"))
        assert "read_file" in names and not {"write_memory", "read_memory", "search_memory"} & names
        assert "group-brief-style" not in str(parts)
        await withdraw("42", 456, disband=True)
        assert not notebook.exists()
        _, parts = await group_answer("42", 456, "125", answer("rejoined"))
        assert "group-brief-style" not in str(parts)
        await groups.remember(room, "decision", "date", "public-date", source="note")
        with group_run.set(GroupRun("123", 456, GroupContext(await groups.state(room), qa_topic.id))):
            await run(answer("", tool_calls=[call("search_group_memory", "lookup", query="date")]),
                      answer("public-date"), group_id=456)
        assert "search_group_memory" in calls[0][0] and "public-date" in str(calls[1][1][-1].content)
        msg = GroupMessage(id="1", text="task", addressed=True, task=True)
        topic = await groups.begin(room,msg,await groups.route(room,msg))
        await groups.remember(room,"decision","release","Friday-public",source="222")
        async def group_host(harness):
            additions=iter([[], [{"actor":"124","text":"also Linux"}]])
            cap=GroupContext(await groups.state(room),topic.id,updates=lambda: next(additions,[]))
            data=GroupRun("123",456,cap,harness=harness, memory_store=GroupAccount("42", 456, "123").memory_store)
            with group_run.set(data):
                result=await run(answer("",tool_calls=[call("run_code","group-math",code="6 * 7")]),
                                 answer("",tool_calls=[call("ask_user_question","platform",questions=[
                                     {"header":"系统","question":"还有哪个平台？","options":[{"label":"Linux"},{"label":"macOS"}]}
                                 ])]), answer("group done"), group_id=456)
            assert private_run.get() is None
            return result["response"]["messages"][-1].text
        async with groups.runtime(harness=group_host,verifier=lambda _:True,advanced=AdvancedHarness(resolve_before_asking=True)) as agent:
            work=await groups.submit(room,agent,topic.id,msg.id,"calculate")
            done=await agent.tick(room,work.id)
            assert done.status=="completed", (done, calls[-1][0])
            assert {"run_code","run_workflow","delegate_task","answer_task","advisor","ask_user"}<=calls[0][0]
            assert not {"propose_private_skill","private_task_status","write_file"} & calls[0][0]
            assert "write_memory" in calls[0][0]
            assert "Friday-public" in str(calls[0][1]) and "also Linux" in str(calls[1][1])
            assert "尚未向用户提问" in str(calls[2][1]) and not done.questions and not done.answers
            assert "42" in str(calls[1][1]) and "stable-preference" not in str(calls[0][1])
        async def group_write(harness):
            data=GroupRun("123",456,GroupContext(await groups.state(room),topic.id),harness=harness)
            with group_run.set(data):
                if not harness.task.answers:
                    await run(answer("",tool_calls=[call("guarded_write","group-write")]),group_id=456)
                    return None
                await run(answer("authorized"),group_id=456)
                return "authorized"
        prior=list(writes)
        async with groups.runtime(harness=group_write,verifier=lambda _:True,advanced=AdvancedHarness(code=False,resolve_before_asking=True)) as agent:
            await agent.submit(room,"write","write")
            waiting=await agent.tick(room,"write")
            assert waiting.status=="waiting" and writes==prior and "run_code" not in calls[0][0], waiting
            await agent.answer(room,"write",{waiting.questions[0].id:"批准"})
            completed=await agent.tick(room,"write")
            assert completed.status=="completed" and writes==[*prior,("123","member","group-write")],(completed,writes)
            assert await agent.tick(room,"write") is None
        await groups.configure(room,GroupProfile(scopes=[]))
        with group_run.set(GroupRun("123",456,GroupContext(await groups.state(room),topic.id), memory_store=GroupAccount("42",456,"123").memory_store)):
            await run(answer("restricted"),group_id=456)
            assert not {"guarded_write","read_file","delegate_task","write_memory","web_search"} & calls[0][0], calls[0][0]
    assert group_run.get() is None
    runtime = original_runtime
    await run(answer("", tool_calls=[call("search_messages","group-quota")]), answer("partial"),
              group_id="456", tool_overrides=(search_messages,))
    assert "限流" in str(calls[1][1]) and "confidential provider" not in str(calls[1][1])
    with private_run.set(PrivateRun("123", scopes=frozenset({"web"}))):
        await run(answer("scoped"))
        assert not {"write_file", "read_file", "read_memory", "write_memory", "delegate_task"} & calls[0][0], calls[0][0]
        assert "stable-preference" not in str(calls[0][1])
    assert Path("cache/sandbox/harness/dm-123/main").is_dir()
    (soul.parent / "revoked.md").write_text("matching-key secret-attachment")
    await run(answer("", tool_calls=[call("search_memory", "search", query="matching-key")]), answer("checked"))
    assert all("secret-attachment" not in str(msg) for msg in calls[-1][1])

    secret = "sk-" + "Z" * 32
    await run(answer("next"), prompt="sensitive " + secret)
    assert any("stable-preference" in str(msg) for msg in calls[0][1])
    assert all(secret not in str(msg) and "turn-only-task" not in str(msg) for msg in calls[0][1])
    assert sum("sensitive" in str(msg) for msg in calls[0][1] if isinstance(msg, pai.UserPromptPart)) == 1

    await run(answer("", tool_calls=[call("write_file", "save", path="/local.txt", content="workspace-data")]),
              answer("", tool_calls=[call("read_file", "fetch", path="/local.txt")]), answer("read"))
    assert (directory / "local.txt").read_text() == "workspace-data"
    assert "workspace-data" in str(calls[-1][1][-1].content)

    await run(answer("", tool_calls=[call("write_file", "deny", path="/memory/dm-123/SOUL.md", content="bad")]),
              answer("denied"))
    assert "stable-preference" in soul.read_text()
    assert str(directory.resolve()) not in str(calls[-1][1][-1].content)


    await run(answer("{}"), job_prompt="daily-news", pinned_skills=("daily-news",),
              allow_local_tools=False, allow_native_web_search=False)
    assert not calls[0][0] and not any("remember-this" in str(msg) for msg in calls[0][1])
    assert any('name="daily-news"' in str(msg) for msg in calls[0][1]), calls[0][1]

    media = await run(pai.ModelResponse(parts=[pai.FilePart(pai.BinaryContent(data=b"image", media_type="image/png"))]))
    assert len(calls) == 1 and media["artifacts"][0].data == b"image", media

    cognitive.create_agent_model = lambda **kw: scripted_model(observe=observe, responses=[answer("", tool_calls=[
        call("uncertain_write", "first"), call("guarded_write", "never"),
    ])])
    writes.clear()
    failed = await runtime.run(AgentRuntimeRequest(
        prompt="write", user_id="123", tool_overrides=(uncertain_write,),
    ))
    assert failed["error_code"] == "tool_execution_uncertain" and writes == ["uncertain"], failed
    assert "private receipt" not in str(failed)

    cognitive.create_agent_model = lambda **kw: scripted_model(observe=observe, responses=[answer("", tool_calls=[call("pending", "wait")])])
    running = asyncio.create_task(runtime.run(AgentRuntimeRequest(
        prompt="wait", user_id="123", tool_overrides=(pending,),
    )))
    await asyncio.wait_for(started.wait(), timeout=5)
    running.cancel()
    try:
        await running
    except asyncio.CancelledError:
        pass
    else:
        raise AssertionError("turn swallowed cancellation")
    await asyncio.wait_for(run(answer("lock released")), timeout=5)

    workspace = HarnessWorkspace(directory, soul.parent, ["/.qq-turn", "/conversation_history", "/revoked"])
    if sys.platform != "win32":
        (directory / "link").symlink_to(soul.resolve())
        try:
            await workspace.read_bytes("/link")
        except PermissionError:
            pass
        else:
            raise AssertionError("symlink escape")
    for path in ["/memory/dm-123/.harness/main", "/.qq-turn/temp", "/conversation_history/note", "/revoked", "/memory/other/SOUL.md", "/../escape"]:
        try:
            await workspace.read_bytes(path)
        except PermissionError:
            pass
        else:
            raise AssertionError(path)
    workspace.skills = Path("fixture-skills").resolve()
    for path in ["/skills/qq-group/SKILL.md", "/memory/dm-123/SOUL.md"]:
        try:
            await workspace.write_bytes(path, b"bad")
        except WorkspaceReadOnlyError:
            pass
        else:
            raise AssertionError(path)

asyncio.run(main())
'''
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script, str(Path(__file__).resolve().parents[2])],
        cwd=tmp_path, capture_output=True, text=True, timeout=90,
    )
    assert result.returncode == 0, result.stdout + result.stderr
