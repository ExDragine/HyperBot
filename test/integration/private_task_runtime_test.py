"""Offline QQ turns through the locked Harness stores, including a simulated restart."""

# ruff: noqa: S101
import subprocess
import sys
from pathlib import Path


def test_native_questions_and_checkpoints(tmp_path):
    script = r'''
import asyncio
import re
import sys

sys.path.insert(0, sys.argv[1])
from test.integration.scripted_model import answer, exercise, scripted_model, pai
from utils.agent_context import AgentContext
from utils.agent_protocol import ConversationRef
from utils.agents.private_turn import PrivateChatRun
from utils.agents.private_tasks import PrivateTask
from pydantic_ai_harness.step_persistence import SqliteStepStore, ToolEffectRecord
from utils.agents.qq_turn import bind_turn
from utils.agents.workspace import prepare_workspace
from utils.tool_registry import tool
from utils.configs import EnvConfig

observed = []
reads = []

@tool
async def search_messages(long: bool = False) -> str:
    """Look up one synthetic record."""
    reads.append(1)
    if long:
        return "alpha line\n" * 2000 + "middle_needle\n" + "beta line\n" * 2000
    return 'evidence-123'

async def run(text, responses, bot="11", actor="22"):
    root, memory = prepare_workspace("sandbox", actor)
    ctx = AgentContext(actor, None, None, root, ConversationRef("qq", bot, "private", actor))
    model = scripted_model(responses, observe=lambda names, parts: observed.append((names, parts)))
    with bind_turn(PrivateChatRun(actor, input_text=text)):
        result = await exercise(model, [search_messages], prompt=text, context=ctx, memory=memory)
    return result["messages"][-1].text

ask = {"name":"ask_user_question", "id":"question", "args":{"questions":[
    {"header":"Format","question":"Which format?", "options":[{"label":"PDF"},{"label":"DOCX"}]}
]}}
lookup = {"name":"search_messages", "id":"read", "args":{}}

async def main():
    question = await run("make report", [answer(tool_calls=[ask])])
    assert "Which format?" in question, question
    assert {"ask_user_question","read_work_log","search_work_log"} <= observed[0][0], observed[0][0]
    token = re.search("继续任务 ([a-f0-9]+)", question)[1]
    command = "继续任务 " + token + " PDF"
    assert "没有" in await run(command, [], bot="12")
    assert "没有" in await run(command, [], actor="23")
    assert "编号" in await run("继续任务 bad PDF", [])
    assert await run(command, [answer("done")]) == "done"
    assert any(isinstance(p,pai.ToolReturnPart) and p.tool_call_id=="question" and "PDF" in str(p.content)
               for p in observed[-1][1]), observed[-1]
    assert "没有" in await run(command, [])

    EnvConfig.AGENT_TOOL_BUDGETS = {"search_messages": 1}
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
    assert await run("恢复任务", [answer("recovered")]) == "recovered"
    assert not observed[-1][0] and "evidence-123" in str(observed[-1][1])
    assert len(reads) == 1, reads
    assert "没有" in await run("恢复任务", [])

    task = PrivateTask.for_chat("11", "22", "fresh")
    await task.prepare()
    store = SqliteStepStore(database=task.active / "steps.db")
    from pydantic_ai_harness.step_persistence import RunRecord
    await store.register_run(RunRecord(run_id="main"))
    await store.record_tool_effect(ToolEffectRecord(run_id="main", tool_call_id="send", tool_name="send_file",
                                                   status="started"))
    assert "结果不明" in await run("恢复任务", [])
    assert "清除" in await run("取消继续", [])
    assert not task.active.exists()

    await run("ask again", [answer(tool_calls=[ask])])
    import os
    os.utime(task.pending / "code", (1,1))
    assert "没有" in await run(command, [])
    assert not task.pending.exists()
    EnvConfig.PRIVATE_TASK_PERSISTENCE = False
    await run("normal", [answer("plain")])
    assert "ask_user_question" not in observed[-1][0] and not task.active.exists()

asyncio.run(main())
'''
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script, str(Path(__file__).resolve().parents[2])],
        cwd=tmp_path, capture_output=True, text=True, timeout=90,
    )
    assert result.returncode == 0, result.stdout + result.stderr
