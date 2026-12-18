"""QQ skill exposure, authorization and context accounting in both agent runtimes."""

# ruff: noqa: S101
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("runtime", ["deepagents", "pydantic_ai"])
def test_qq_tools_are_disclosed_for_a_single_turn(tmp_path, runtime):
    (tmp_path / "mcp.json").write_text("{}", encoding="utf-8")
    script = r'''
import asyncio
import json
import sys
sys.path.insert(0, sys.argv[1])
import nonebot
nonebot.init(driver="~fastapi", log_level="ERROR")
nonebot.require("nonebot_plugin_alconna")
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage
from langchain_core.utils.function_calling import convert_to_openai_tool
from utils.agents import cognitive
from utils.agents.session_context import QQ_TRIGGER_ID_PREFIX
from utils.configs import EnvConfig
from utils.database import MessageDatabase
from tools import agent_tools

seen = []
class Recorder(FakeMessagesListChatModel):
    def bind_tools(self, tools, **kwargs):
        return self.bind(tools=[convert_to_openai_tool(tool) for tool in tools])

    def _generate(self, messages, *args, **kwargs):
        seen.append(({t["function"]["name"] for t in kwargs["tools"]}, messages))
        return super()._generate(messages, *args, **kwargs)

async def no_capture(_):
    return set()

async def main():
    EnvConfig.AGENT_RUNTIME = sys.argv[2]
    MessageDatabase()
    EnvConfig.ADVAN_MODEL = "contract-model"
    cognitive.detect_browser_capture_intent = no_capture
    cognitive.build_document_subagent = cognitive.build_document_spec = lambda: None
    load = ({"name": "load_capability", "args": {"id": "qq-group"}, "id": "read"}
            if sys.argv[2] == "pydantic_ai" else
            {"name": "read_file", "args": {"file_path": "/skills/qq-group/SKILL.md"}, "id": "read"})
    model = Recorder(responses=[
        AIMessage(content="", tool_calls=[load]),
        AIMessage(content="", tool_calls=[{"name": "set_group_name", "args": {"new_group_name":"example"}, "id":"change"}]),
        AIMessage("权限不足"),
        AIMessage("你好"),
    ], tags=["frontier:main"])
    cognitive.create_llm = lambda **kwargs: model
    agent = cognitive.FrontierCognitive()
    async def run(i):
        current = {"role":"user", "content":"改群名" if i == 1 else "你好","id":QQ_TRIGGER_ID_PREFIX+str(i)}
        history = [
            {"role":"user","content":"旧消息","id":"qq:session:turn:10:input"},
            {"role":"assistant","content":"旧回答","id":"qq:session:reply:11"},
        ]
        result = await agent.chat_agent(
            [*history, current], user_id="123", user_name="offline", group_id=42,
            group_member_role="member", conversation=cognitive.ConversationRef("qq", "99", "group", "42"),
            capabilities=frozenset({"platform:qq","qq:tools"}), tool_overrides=tuple(agent_tools.direct_tools),
            allow_native_web_search=False,
        )
        assert result["status"] == "success", result
        return result["usage"]["calls"]
    calls = await run(1)
    await run(2)
    assert len(seen) == 4, [s for s,_ in seen]
    assert ["set_group_name" in names for names,_ in seen] == [False,True,True,False]
    assert all("get_recent_conversation" in names and "get_paint" not in names for names,_ in seen)
    assert not any(m.additional_kwargs.get("lc_source") == "pinned_skill" for _,msgs in seen for m in msgs)
    assert "管理员" in seen[2][1][-1].text, seen[2][1][-1]
    parts = [call["estimated"] for call in calls]
    assert parts[0]["history"] and parts[0]["tools"] and parts[0]["current"], parts
    assert parts[1]["tools"] > parts[0]["tools"] and parts[1]["skills"] > 0, parts
    assert parts[2]["tool_results"] > 0 and "旧消息" not in json.dumps(calls,ensure_ascii=False), parts
    print("QQ breakdown", parts)

asyncio.run(main())
'''
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script, str(Path(__file__).resolve().parents[2]), runtime],
        cwd=tmp_path, capture_output=True, text=True, timeout=90,
    )
    assert result.returncode == 0, result.stdout + result.stderr
