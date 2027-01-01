"""Offline QQ turns through the locked Harness stores, including a simulated restart."""

# ruff: noqa: S101
import subprocess
import sys
from pathlib import Path


def test_native_questions_and_checkpoints(tmp_path):
    script = r'''
import asyncio
import os
import re
import sys
from decimal import Decimal
from time import time
from unittest.mock import patch

sys.path.insert(0, sys.argv[1])
from test.integration.scripted_model import answer, exercise, scripted_model, pai
from pydantic_ai.usage import RequestUsage
from core.contracts.agent_context import AgentContext
from core.contracts import ConversationRef
from core.infrastructure.weekly_budget import WeeklyBudget
from core.application.qq.private_turn import PrivateChatRun
from core.application.qq.group_turn import GroupRun
from core.application.qq.checkpoints import GroupCheckpoint
from core.contracts.recovery import GroupSources
from core.runtime.qq_tasks import QqTask
from pydantic_ai_harness.step_persistence import ContinuableSnapshot, RunRecord, SqliteStepStore, ToolEffectRecord
from core.application.qq.qq_turn import bind_turn
from core.runtime.tool_errors import AgentBudgetExceeded
from core.runtime.workspace import prepare_workspace
from core.capabilities.tool_registry import tool
from test.configuration import overrides

observed = []
reads = []

@tool
async def search_messages(long: bool = False) -> str:
    """Look up one synthetic record."""
    reads.append(1)
    if long:
        return "alpha line\n" * 2000 + "middle_needle\n" + "beta line\n" * 2000
    return 'evidence-123'

async def run(text, responses, bot="11", actor="22", *, document=None):
    root, memory = prepare_workspace("sandbox", actor)
    ctx = AgentContext(actor, None, None, root, ConversationRef("qq", bot, "private", actor))
    model = scripted_model(responses, observe=lambda names, parts: observed.append((names, parts)))
    with bind_turn(PrivateChatRun(actor, input_text=text)):
        result = await exercise(model, [search_messages], prompt=text, context=ctx, memory=memory, document=document)
    return result["messages"][-1].text

ask = {"name":"ask_user_question", "id":"question", "args":{"questions":[
    {"header":"Format","question":"Which format?", "options":[{"label":"PDF"},{"label":"DOCX"}]}
]}}
lookup = {"name":"search_messages", "id":"read", "args":{}}

async def group(text, replies, *, bot="11", actor="22", room=42, addressed=True, valid=True, document=None):
    async def authorize(prior):
        assert "101" in prior.sequences
        return valid
    root, memory = prepare_workspace("sandbox", f"group-{room}")
    ctx = AgentContext(actor, room, None, root, ConversationRef("qq", bot, "group", str(room)))
    checkpoint = GroupCheckpoint(GroupSources(trigger_id=1, sequences=frozenset({"101"})), authorize)
    scope = GroupRun(actor, room, bot_id=bot, addressed=addressed, input_text=text, checkpoint=checkpoint)
    model = scripted_model(replies, observe=lambda names, parts: observed.append((names, parts)))
    with bind_turn(scope):
        result = await exercise(model, [], prompt=text, context=ctx, memory=memory, document=document)
    return result["messages"][-1].text

async def document_task(chat):
    def delegate(messages, info):
        tool_def = next(t for t in info.function_tools if t.name == "delegate_task")
        assert not {"background", "resume"} & tool_def.parameters_json_schema["properties"].keys()
        return answer(tool_calls=[{"name":"delegate_task", "id":"doc",
                                   "args":{"agent_name":"document-agent", "task":"compare reports"}}])

    document = dict(name="document-agent", description="Read reports", system_prompt="Read only",
                    middleware=[], model=scripted_model([answer("report-evidence-42, format missing")]))
    add = {"name":"add_task", "id":"item", "args":{"content":"compare-facts-42"}}
    plan = {"name":"read_plan", "id":"plan", "args":{}}
    question = await chat("compare reports", [answer(tool_calls=[add]), delegate, answer(tool_calls=[ask])],
                          document=document)
    command = re.search(r"继续任务 [a-f0-9]+", question)[0] + " PDF"
    await chat("other", [answer(tool_calls=[plan]), answer("fresh")])
    assert "compare-facts-42" not in str(observed[-1][1])
    assert await chat(command, [answer(tool_calls=[plan]), answer("done")], document=document) == "done"
    receipts = {p.tool_call_id:str(p.content) for p in observed[-1][1] if isinstance(p, pai.ToolReturnPart)}
    assert "report-evidence-42" in receipts["doc"] and "PDF" in receipts["question"], receipts
    assert "compare-facts-42" in receipts["plan"], receipts

async def group_tasks():
    checkpoint = GroupCheckpoint(GroupSources(trigger_id=10, sequences={"10"}), None)
    stale = QqTask.for_group("11", 77, "22", "", checkpoint)
    stale.pending.mkdir(parents=True)
    code = stale.pending / "code"
    code.write_text("first")
    sources = stale.pending / "sources.json"
    sources.write_text(checkpoint.sources.model_dump_json())
    stale._question([], "first")
    checkpoint.record_delivery({"11"})
    checkpoint.record_delivery({"12"})
    assert GroupSources.model_validate_json(sources.read_bytes()).sequences == {"10", "11", "12"}
    code.write_text("second")
    newer = GroupSources(trigger_id=20, sequences={"20"})
    sources.write_text(newer.model_dump_json())
    checkpoint.record_delivery({"13"})
    assert GroupSources.model_validate_json(sources.read_bytes()) == newer

    question = await group("report", [answer(tool_calls=[ask])])
    assert "发起人" in question and "ask_user_question" in observed[-1][0]
    command = re.search(r"继续任务 [a-f0-9]+", question)[0] + " PDF"
    for other in ({"actor":"23"}, {"room":43}, {"bot":"12"}):
        assert "没有" in await group(command, [], **other)
    assert "没有" in await run(command, [])
    await group("ordinary", [answer("ok")], addressed=False)
    assert "ask_user_question" not in observed[-1][0]
    assert await group("继续任务", []) == question
    assert await group(command, [answer("done")]) == "done"
    assert "没有" in await group(command, [])
    await group("new question", [answer(tool_calls=[ask])])
    assert "没有" in await group("继续任务", [], valid=False)
    assert "没有" in await group("继续任务", [])

async def main():
    question = await run("make report", [answer(tool_calls=[ask])])
    assert "Which format?" in question, question
    assert {"ask_user_question","read_work_log","search_work_log"} <= observed[0][0], observed[0][0]
    token = re.search("继续任务 ([a-f0-9]+)", question)[1]
    command = "继续任务 " + token + " PDF"
    assert "没有" in await run(command, [], bot="12")
    assert "没有" in await run(command, [], actor="23")
    assert "没有" in await run("继续任务", [], bot="12")
    assert "没有" in await run("继续任务", [], actor="23")
    assert "编号" in await run("继续任务 bad PDF", [])
    assert await run(command, [answer("done")]) == "done"
    assert any(isinstance(p,pai.ToolReturnPart) and p.tool_call_id=="question" and "PDF" in str(p.content)
               for p in observed[-1][1]), observed[-1]
    assert "没有" in await run(command, [])

    overrides().AGENT_TOOL_BUDGETS = {"search_messages": 1}
    assert await run("look", [answer(tool_calls=[lookup]),answer(tool_calls=[dict(lookup,id="next")]),
                              answer("limited")]) == "limited"
    assert len(reads) == 1, reads

    search = {"name":"search_work_log", "id":"find", "args":{"query":"evidence"}}
    await run("consult log", [answer(tool_calls=[lookup]), answer(tool_calls=[search]), answer("found")])
    def matches():
        return next(p.content for p in observed[-1][1] if isinstance(p, pai.ToolReturnPart) and p.tool_call_id=="find")
    assert "evidence-123" in str(matches()), matches()
    await run("new task", [answer(tool_calls=[search]), answer("empty")])
    assert "evidence-123" not in str(matches()), matches()
    reads.clear()
    long_call = dict(lookup, args={"long":True})
    page = {"name":"read_work_log", "id":"page", "args":{"seq":1, "pattern":"middle_needle"}}
    await run("read large result", [answer(tool_calls=[long_call]), answer(tool_calls=[page]), answer("paged")])
    receipts = {p.tool_call_id:str(p.content) for p in observed[-1][1] if isinstance(p,pai.ToolReturnPart)}
    assert "middle_needle" not in receipts["read"] and "middle_needle" in receipts["page"], receipts.keys()
    assert len(reads) == 1
    reads.clear()

    def interrupt(*args):
        raise RuntimeError("simulated interruption")
    try:
        await run("research", [answer(tool_calls=[lookup]), interrupt])
    except RuntimeError as err:
        assert "simulated interruption" in str(err), err
    else:
        raise AssertionError("expected interruption")
    checkpoint = QqTask.for_chat("11", "22", "").active / "steps.db"
    modified = checkpoint.stat().st_mtime_ns
    try:
        await run("恢复任务", [interrupt])
    except RuntimeError as err:
        assert "simulated interruption" in str(err), err
    else:
        raise AssertionError("expected interrupted summary")
    assert not observed[-1][0] and "evidence-123" in str(observed[-1][1])
    assert checkpoint.stat().st_mtime_ns == modified
    try:
        await run("恢复任务", [answer(tool_calls=[dict(lookup, id="forbidden")])])
    except AgentBudgetExceeded:
        pass
    else:
        raise AssertionError("recovery should reject tool calls")
    assert not observed[-1][0] and checkpoint.stat().st_mtime_ns == modified
    with patch.object(SqliteStepStore, "latest_snapshot", autospec=True,
                      side_effect=SqliteStepStore.latest_snapshot) as load:
        assert await run("恢复任务", [answer("recovered")]) == "recovered"
        assert load.await_count == 1
    assert not observed[-1][0] and "evidence-123" in str(observed[-1][1])
    assert len(reads) == 1, reads
    assert "没有" in await run("恢复任务", [])

    task = QqTask.for_chat("11", "22", "fresh")
    await task.begin()
    store = SqliteStepStore(database=task.active / "steps.db")
    await store.register_run(RunRecord(run_id="main"))
    # Do not fall back to an older complete step when the most recent step was interrupted.
    done = pai.ModelRequest(parts=[pai.ToolReturnPart("search_messages", "old", tool_call_id="read")])
    await store.save_snapshot(ContinuableSnapshot(run_id="main", step_index=1, messages=[done]))
    # A late acknowledgement from another connection cannot discard the new run.
    late = QqTask.for_chat("11", "22", "恢复任务")
    assert await late.prepare() is None and late.recovery
    task.active.rename(task.root / "saved-run")
    await task.begin()
    new_file = task.active / "steps.db"
    new_file.write_bytes(b"new")
    await late.clear_recovery()
    assert new_file.read_bytes() == b"new"
    new_file.unlink()
    task.active.rmdir()
    (task.root / "saved-run").rename(task.active)
    await store.save_snapshot(ContinuableSnapshot(run_id="main", step_index=2, state="interrupted", messages=[done]))
    assert "没有" in await run("恢复任务", [])
    await store.record_tool_effect(ToolEffectRecord(run_id="main", tool_call_id="send", tool_name="send_file",
                                                   status="started"))
    # A failed recovery can create and remove SQLite WAL files, touching the directory.
    now = int(time())
    old = now - 23 * 3600
    os.utime(task.active / "steps.db", (old, old))
    os.utime(task.active, (old, old))
    assert "结果不明" in await run("恢复任务", [])
    os.utime(task.active, (now, now))
    with patch("core.runtime.qq_tasks.time", return_value=now + 2 * 3600):
        assert "没有" in await run("恢复任务", [])
    assert not task.active.exists()

    await run("question to cancel", [answer(tool_calls=[ask])])
    await task.begin()
    assert task.active.exists() and task.pending.exists()
    assert "清除" in await run("取消继续", [])
    assert not task.active.exists() and not task.pending.exists()

    repeat = await run("ask again", [answer(tool_calls=[ask])])
    os.utime(task.pending / "code", (old, old))
    assert await run("继续任务", []) == repeat
    with patch("core.runtime.qq_tasks.time", return_value=now + 3600):
        assert "没有" in await run("继续任务", [])
    assert not task.pending.exists()
    await group_tasks()
    await document_task(run)
    await document_task(group)
    overrides().PRIVATE_TASK_PERSISTENCE = False
    await run("normal", [answer("plain")])
    assert "ask_user_question" not in observed[-1][0] and not task.active.exists()

    # The final provider response itself can reach the 90% spent threshold.
    overrides().QQ_WEEKLY_USD_LIMIT = 100
    root, memory = prepare_workspace("sandbox", "77")
    ctx = AgentContext("77", None, None, root, ConversationRef("qq", "11", "private", "77"))
    for tokens, low in [(89, False), (1, True), (10, False)]:
        message = answer("ok")
        message.usage = RequestUsage(input_tokens=tokens * 1000, cost=Decimal(tokens))
        scope = PrivateChatRun("77")
        with bind_turn(scope):
            await exercise(scripted_model([message]), [], context=ctx, memory=memory)
        assert scope.low_weekly_quota is low

    # A billable final answer violating the tool boundary is still charged exactly once.
    overrides().AGENT_MODEL_CALL_LIMIT = 1
    overrides().AGENT_MODEL_ATTEMPT_LIMIT = 1
    message = answer(tool_calls=[lookup])
    message.usage = RequestUsage(input_tokens=17, output_tokens=2, cost=Decimal(19))
    reads.clear()
    try:
        await run("finish", [message], actor="78")
    except AgentBudgetExceeded:
        pass
    else:
        raise AssertionError("expected final tool rejection")
    assert not reads and await WeeklyBudget("78", 100).remaining() == 81

asyncio.run(main())
'''
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script, str(Path(__file__).resolve().parents[2])],
        cwd=tmp_path, capture_output=True, text=True, timeout=90,
    )
    assert result.returncode == 0, result.stdout + result.stderr
