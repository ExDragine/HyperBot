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
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, sys.argv[1])

from pydantic_ai.workspaces import WorkspaceReadOnlyError
from core.contracts.agent_context import AgentContext
from core.capabilities.tool_registry import tool
from test.integration.scripted_model import answer, scripted_model, pai
from core.runtime import cognitive
from core.contracts.runtime import AgentRuntimeRequest
from core.runtime.runtime_gateway import HyperBotRuntime
from core.runtime.subagents import document
from core.runtime.harness_workspace import HarnessWorkspace
from core.application.qq.private_turn import PrivateRun, private_run
from core.providers.web_search import WebSearch

calls, events, writes = [], [], []

def observe(names, parts):
    calls.append((names, parts))

def call(name, identity, **args):
    return {"name": name, "id": identity, "args": args}

@tool
async def guarded_write(context: AgentContext, tool_call_id: str) -> str:
    """Record trusted identity instead of sending a message."""
    writes.append((context.user_id, context.group_member_role, tool_call_id))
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
    cognitive.agent_tools = SimpleNamespace(
        direct_tools=[guarded_write], skill_tools=[set_group_name], restricted_tools=[],
        is_read_only_tool=lambda item: item is search_messages,
    )
    child = scripted_model(observe=observe, responses=[
        answer("", tool_calls=[call("read_file", "read", path="/note.txt")]), answer("document result"),
    ])
    document.create_agent_model = lambda **kw: child
    runtime = HyperBotRuntime()
    directory = Path("cache/sandbox/workspaces/dm-123")
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "note.txt").write_text("sample-note")
    soul = Path("cache/sandbox/memory/dm-123/SOUL.md")
    soul.parent.mkdir(parents=True, exist_ok=True)
    soul.write_text("remember-this")
    async def run(*answers, prompt="question", user_id="123", **options):
        calls.clear()
        events.clear()
        model = scripted_model(observe=observe, responses=list(answers))
        cognitive.create_agent_model = lambda **kw: model
        result = await runtime._execute(AgentRuntimeRequest(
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
        answer("checking", tool_calls=[call("guarded_write", "spoof", context={"user_id":"spoof"})]),
        answer("checking", tool_calls=[call("guarded_write", "allowed")]),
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
    assert not {"list_tasks", "check_task", "answer_task", "message_task", "cancel_task"} & calls[0][0]
    assert calls[1][0] == {"read_file", "list_directory", "search_files", "find_files"}, calls[1][0]
    def last_tool(parts):
        return str(next(part.content for part in reversed(parts) if isinstance(part, pai.ToolReturnPart)))
    assert "sample-note" in last_tool(calls[2][1]) and "document result" in last_tool(calls[3][1])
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
    await run(answer("new turn"))
    assert "turn-only-task" not in str(calls[0][1])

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

    from core.application.qq.group_turn import GroupRun, group_run
    from core.runtime.entry_policy import clear_group_memory

    async def group_answer(bot, gid, actor, *answers):
        with group_run.set(GroupRun(actor, gid, bot_id=bot)):
            await run(*answers, group_id=gid, user_id=actor)
        return calls[0]

    original_runtime = runtime
    runtime = HyperBotRuntime()
    child = scripted_model(observe=observe, responses=[
        answer("", tool_calls=[call("read_file", "group-read", path="/note.txt")]), answer("group document result"),
    ])
    names, parts = await group_answer("42", 456, "123", answer("给出时间和地点。"))
    assert len(calls) == 1 and "一到三句" in str(parts)
    assert "Asia/Shanghai" in str(parts)
    assert {"load_capability", "read_file", "web_search", "add_task", "write_plan", "delegate_task"} <= names, names
    assert not {"guarded_write", "set_group_name", "write_file", "execute", "ask_user_question"} & names, names
    Path("cache/sandbox/workspaces/group-456/note.txt").write_text("group-only-note")
    await group_answer("42", 456, "123", answer("", tool_calls=[
        call("delegate_task", "group-delegate", task="read note", agent_name="document-agent"),
    ]), answer("finished"))
    assert not {"list_tasks", "check_task", "answer_task", "message_task", "cancel_task"} & calls[0][0]
    assert calls[1][0] == {"read_file", "list_directory", "search_files", "find_files"}
    assert "group-only-note" in last_tool(calls[2][1]) and "group document result" in last_tool(calls[3][1])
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
    # A credential cannot enter the shared notebook.
    await group_answer("42", 456, "126",
        answer("", tool_calls=[call("write_memory", "unsafe", content="password: example-test-value")]),
        answer("declined"))
    # Existing on-disk address for bot 42 and group 456, independent of the current implementation.
    scope = "56d0518a003a7bf27fa342b4ca93fa25e079d9077be4d9036de77c985d294426"
    notebook = Path("cache/hyperbot/groups/notebooks") / scope / "SOUL.md"
    assert "group-brief-style" in notebook.read_text() and "example-test-value" not in notebook.read_text()
    await clear_group_memory("42", 456)
    assert not notebook.exists() and group_run.get() is None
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
    assert "workspace-data" in last_tool(calls[-1][1])

    await run(answer("", tool_calls=[call("write_file", "deny", path="/memory/dm-123/SOUL.md", content="bad")]),
              answer("denied"))
    assert "stable-preference" in soul.read_text()
    assert str(directory.resolve()) not in last_tool(calls[-1][1])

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
    failed = await runtime._execute(AgentRuntimeRequest(
        prompt="write", user_id="123", tool_overrides=(uncertain_write,),
    ))
    assert failed["error_code"] == "tool_execution_uncertain" and writes == ["uncertain"], failed
    assert "private receipt" not in str(failed)

    cognitive.create_agent_model = lambda **kw: scripted_model(observe=observe, responses=[answer("", tool_calls=[call("pending", "wait")])])
    running = asyncio.create_task(runtime._execute(AgentRuntimeRequest(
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
