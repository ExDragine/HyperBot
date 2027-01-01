"""Exercise a real Harness turn in a host without the QQ transport."""

# ruff: noqa: S101

import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.agent_eval
@pytest.mark.usefixtures("offline_agent_eval")
def test_standalone_harness_without_qq_host(tmp_path):
    (tmp_path / "env.toml").write_text(
        'config_version=2\n[models]\nadvanced_model="contract-model"\n', encoding="utf-8",
    )
    (tmp_path / "mcp.json").write_text("{}", encoding="utf-8")
    script = r'''
import asyncio
import sys

sys.path.insert(0, sys.argv[1])
blocked = []

class NoTransport:
    def find_spec(self, name, path=None, target=None):
        if name.startswith(("nonebot", "plugins.", "tools.milky_", "core.providers.deepseek.tools")) or name in {
            "plugins", "core.adapters.milky.alconna", "core.adapters.milky.message", "core.application.qq.milky_tools", "tools.memory", "tools.adapter",
            "tools.scheduled_task", "tools.reminder",
        }:
            blocked.append(name)
            raise AssertionError(f"Unexpected transport import: {name}")

sys.meta_path.insert(0, NoTransport())

from test.integration.scripted_model import answer, scripted_model
from core.contracts import ConversationRef, Participant
from core.runtime import cognitive
from core.contracts.runtime import AgentRuntimeRequest
from core.runtime.runtime_gateway import HyperBotRuntime
from core.runtime.subagents import document
from core.contracts.tools import QQ_TOOL_NAMES
from core.capabilities.tool_registry import tool

seen, events = [], []

async def report(event):
    events.append(event.type)

async def no_capture(_):
    return set()

def observe(names, parts):
    seen.append(names)
    assert not any('<skill name="qq-' in str(part) for part in parts), parts

@tool
async def set_group_name(name: str) -> str:
    """An adapter override cannot grant a reserved QQ operation."""
    raise AssertionError("QQ tool was invoked")

async def main():
    cognitive.detect_browser_capture_intent = no_capture
    cognitive.provider_supports_tool_search = lambda *_: False
    cognitive.provider_hosted_tools_middleware = lambda *a, **kw: None
    document.create_agent_model = lambda **kw: scripted_model([])
    cognitive.create_agent_model = lambda **kw: scripted_model(
        [answer("ok")], observe=observe,
    )
    result = await HyperBotRuntime().prompt(AgentRuntimeRequest(
        prompt="hello",
        conversation=ConversationRef("local", "example", "private", "alice"),
        principal=Participant("alice", "Alice"),
        capabilities=frozenset({"qq:tools"}),
        tool_overrides=(set_group_name,),
        allow_native_web_search=False,
        pinned_skills=("divination", "qq-group"),
    ), progress_reporter=report)
    assert result.status == "success" and result.text == "ok", result
    assert len(seen) == 1 and {"read_file", "write_plan", "list_tarot_spreads"} <= seen[0], seen
    assert not QQ_TOOL_NAMES.intersection(seen[0]), seen
    assert "ask_user_question" not in seen[0]
    assert events[-1] == "done", events
    assert not blocked, blocked

asyncio.run(main())
'''
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script, str(Path(__file__).resolve().parents[2])],
        cwd=tmp_path, capture_output=True, text=True, timeout=90,
    )
    assert result.returncode == 0, result.stdout + result.stderr
