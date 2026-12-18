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
from langchain.tools import ToolRuntime, tool
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage
from utils.agents import cognitive
from utils.agents.runtime_gateway import AgentRuntimeRequest, FrontierAgentRuntime
from utils.agents.subagents import document
from utils.agents.harness_workspace import HarnessWorkspace
from utils.configs import EnvConfig
from utils.providers.web_search import NativeWebSearchMiddleware

calls, events, writes = [], [], []

class Model(FakeMessagesListChatModel):
    def bind_tools(self, tools, **kwargs):
        return self.bind(visible=[t.get("function", {}).get("name", t["type"]) if isinstance(t, dict) else t.name for t in tools])

    def _generate(self, messages, *args, **kwargs):
        calls.append((set(kwargs.pop("visible", [])), messages))
        return super()._generate(messages, *args, **kwargs)

def call(name, identity, **args):
    return {"name": name, "id": identity, "args": args}

@tool
async def guarded_write(runtime: ToolRuntime) -> str:
    """Record trusted identity instead of sending a message."""
    writes.append((runtime.context.user_id, runtime.context.group_member_role, runtime.tool_call_id))
    return "done"

@tool
async def set_group_name(new_group_name: str) -> str:
    """A gated operation."""
    writes.append(new_group_name)
    return "changed"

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

def no_graph(*args, **kwargs):
    raise AssertionError("Pydantic runtime must never start or retry the DeepAgents graph")

async def main():
    assert EnvConfig.AGENT_RUNTIME == "pydantic_ai"
    cognitive.create_deep_agent = no_graph
    cognitive.build_agent_backend = cognitive.tool_error_middleware = no_graph
    cognitive.build_document_subagent = no_graph
    cognitive.FilesystemMiddleware = cognitive.MemoryMiddleware = no_graph
    cognitive.CompactSkillsMiddleware = cognitive.TurnSkillsMiddleware = no_graph
    cognitive.detect_browser_capture_intent = no_capture
    cognitive.native_web_search_support = lambda *_: (True, "offline")
    cognitive.native_web_search_middleware = lambda *a, **kw: NativeWebSearchMiddleware()
    cognitive.agent_tools = SimpleNamespace(direct_tools=[guarded_write], skill_tools=[set_group_name], restricted_tools=[])
    child = Model(responses=[
        AIMessage("", tool_calls=[call("read_file", "read", path="/note.txt")]), AIMessage("document result"),
    ], tags=["frontier:document"])
    document.create_llm = lambda **kw: child
    runtime = FrontierAgentRuntime()
    directory = Path("cache/sandbox/workspaces/dm-123")
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "note.txt").write_text("sample-note")
    soul = Path("cache/sandbox/memory/dm-123/SOUL.md")
    soul.parent.mkdir(parents=True, exist_ok=True)
    soul.write_text("remember-this")
    async def run(*answers, prompt="question", **options):
        calls.clear()
        events.clear()
        model = Model(responses=list(answers), tags=["frontier:main"])
        cognitive.create_llm = lambda **kw: model
        result = await runtime.run(AgentRuntimeRequest(
            prompt=prompt, user_id="123", group_member_role="member", **options,
        ), progress_reporter=report)
        assert result["status"] in ("success", "silent"), result
        return result

    result = await run(AIMessage("", tool_calls=[
        call("skip_reply", "skip", reason="not_addressed"), call("guarded_write", "late"),
    ]), allow_silent_reply=True)
    assert result["status"] == "silent" and not result["artifacts"]
    assert not writes and len(calls) == 1 and events[-1] == "done", (writes, events)

    result = await run(
        AIMessage("", tool_calls=[call("set_group_name", "guess", new_group_name="forbidden")]),
        AIMessage("checking", tool_calls=[call("guarded_write", "allowed", runtime={"user_id":"spoof"})]),
        AIMessage("ok"),
    )
    assert "set_group_name" not in calls[0][0] and "skip_reply" not in calls[0][0]
    assert "web_search" in calls[0][0] and any("remember-this" in m.text for m in calls[0][1])
    assert writes == [("123", "member", "allowed")], writes
    assert "assistant_preamble" in events and "tool_result" in events

    await run(AIMessage("", tool_calls=[
        call("load_capability", "load", id="qq-group"),
        call("set_group_name", "premature", new_group_name="too early"),
    ]), AIMessage("check permissions"))
    assert writes == [("123", "member", "allowed")], writes
    assert "set_group_name" in calls[-1][0]

    await run(AIMessage("", tool_calls=[call("read_file", "read-skill", path="/skills/qq-group/SKILL.md")]),
              AIMessage("loaded"))
    assert "set_group_name" not in calls[0][0] and "set_group_name" in calls[1][0]
    await run(AIMessage("pinned"), pinned_skills=("qq-group",))
    assert "set_group_name" in calls[0][0]

    result = await run(AIMessage("", tool_calls=[
        call("delegate_task", "delegate", task="read note", agent_name="document-agent"),
    ]), AIMessage("finished"))
    assert len(calls) == 4, calls
    assert calls[1][0] == {"read_file", "list_directory", "search_files", "find_files"}, calls[1][0]
    assert "sample-note" in calls[2][1][-1].text and "document result" in calls[3][1][-1].text
    assert "subagent_start" in events and "subagent_done" in events
    assert result["usage"]["model_calls"] == 4, result["usage"]
    assert result["usage"]["tool_calls"] == 2, result["usage"]

    result = await run(
        AIMessage("", tool_calls=[call("write_memory", "save", content="stable-preference")]),
        AIMessage("", tool_calls=[call("add_task", "plan", content="turn-only-task")]),
        AIMessage("", tool_calls=[call("read_plan", "review")]),
        AIMessage("finished"),
    )
    assert {"write_file", "write_memory", "read_plan", "load_capability", "delegate_task"} <= calls[0][0]
    assert not ({"execute", "task", "write_todos", "ls", "grep", "glob"} & calls[0][0])
    assert "stable-preference" in soul.read_text() and "remember-this" in soul.read_text()
    assert any("turn-only-task" in msg.text for msg in calls[-1][1] if msg.type == "tool")
    assert result["usage"]["tool_calls"] == 3, result["usage"]
    assert Path("cache/sandbox/harness/dm-123/main").is_dir()
    (soul.parent / "revoked.md").write_text("matching-key secret-attachment")
    await run(AIMessage("", tool_calls=[call("search_memory", "search", query="matching-key")]), AIMessage("checked"))
    assert all("secret-attachment" not in msg.text for msg in calls[-1][1])

    secret = "sk-" + "Z" * 32
    await run(AIMessage("next"), prompt="sensitive " + secret)
    assert any("stable-preference" in msg.text for msg in calls[0][1])
    assert all(secret not in msg.text and "turn-only-task" not in msg.text for msg in calls[0][1])
    assert sum("sensitive" in msg.text for msg in calls[0][1] if msg.type == "human") == 1

    await run(AIMessage("", tool_calls=[call("write_file", "save", path="/local.txt", content="workspace-data")]),
              AIMessage("", tool_calls=[call("read_file", "fetch", path="/local.txt")]), AIMessage("read"))
    assert (directory / "local.txt").read_text() == "workspace-data"
    assert "workspace-data" in calls[-1][1][-1].text

    await run(AIMessage("", tool_calls=[call("write_file", "deny", path="/memory/dm-123/SOUL.md", content="bad")]),
              AIMessage("denied"))
    assert "stable-preference" in soul.read_text()
    assert str(directory.resolve()) not in calls[-1][1][-1].text


    await run(AIMessage("{}"), job_prompt="daily-news", pinned_skills=("daily-news",),
              allow_local_tools=False, allow_native_web_search=False)
    assert not calls[0][0] and not any("remember-this" in msg.text for msg in calls[0][1])
    assert any('name="daily-news"' in msg.text for msg in calls[0][1]), calls[0][1]

    media = await run(AIMessage(content=[{"type":"image","mime_type":"image/png","base64":"aW1hZ2U="}]))
    assert len(calls) == 1 and media["artifacts"][0].data == b"image", media

    cognitive.create_llm = lambda **kw: Model(responses=[AIMessage("", tool_calls=[
        call("uncertain_write", "first"), call("guarded_write", "never"),
    ])])
    writes.clear()
    failed = await runtime.run(AgentRuntimeRequest(
        prompt="write", user_id="123", tool_overrides=(uncertain_write,),
    ))
    assert failed["error_code"] == "tool_execution_uncertain" and writes == ["uncertain"], failed
    assert "private receipt" not in str(failed)

    cognitive.create_llm = lambda **kw: Model(responses=[AIMessage("", tool_calls=[call("pending", "wait")])])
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
    await asyncio.wait_for(run(AIMessage("lock released")), timeout=5)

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
