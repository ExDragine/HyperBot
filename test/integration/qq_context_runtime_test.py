"""QQ skill exposure, authorization and context accounting in the Harness."""

# ruff: noqa: S101
import subprocess
import sys
from pathlib import Path


def test_qq_tools_are_disclosed_for_a_single_turn(tmp_path):
    (tmp_path / "mcp.json").write_text("{}", encoding="utf-8")
    script = r'''
import asyncio
import json
import sys
sys.path.insert(0, sys.argv[1])
import nonebot
nonebot.init(driver="~fastapi", log_level="ERROR")
nonebot.require("nonebot_plugin_alconna")
from test.integration.scripted_model import answer, scripted_model, pai
from core.runtime import cognitive
from core.runtime.session_context import QQ_TRIGGER_ID_PREFIX
from test.configuration import overrides
from core.infrastructure.database import MessageDatabase
from tools import agent_tools
from unittest.mock import Mock
from nonebot.adapters.milky import Bot
from core.adapters.milky.bindings.milky_services import MilkyServices
bot = Mock(spec=Bot)
bot.self_id = "99"
host = MilkyServices()
host.get_bot = Mock(side_effect=lambda account: bot if account == "99" else None)

seen = []
def observe(names, parts):
    seen.append((names, parts))

async def no_capture(_):
    return set()

async def main():
    MessageDatabase()
    overrides().ADVAN_MODEL = "contract-model"
    cognitive.detect_browser_capture_intent = no_capture
    cognitive.build_document_spec = lambda: None
    load = {"name": "load_capability", "args": {"id": "qq-group"}, "id": "read"}
    model = scripted_model(observe=observe, responses=[
        answer(content="", tool_calls=[load]),
        answer(content="", tool_calls=[{"name": "set_group_name", "args": {"new_group_name":"example"}, "id":"change"}]),
        answer("权限不足"),
        answer("你好"),
    ])
    cognitive.create_agent_model = lambda **kwargs: model
    agent = cognitive.ChatEngine(qq_services=host)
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
    assert all("get_recent_conversation" in names and "get_paint" in names for names,_ in seen)
    assert all("rich-markdown" not in str(m.content) for _,msgs in seen for m in msgs if isinstance(m, pai.UserPromptPart))
    receipt = next(m for m in seen[2][1] if isinstance(m, pai.ToolReturnPart) and m.tool_call_id == "change")
    assert "管理员" in str(receipt.content), receipt
    host.get_bot.assert_called_once_with("99")
    bot.set_group_name.assert_not_called()
    parts = [call["estimated"] for call in calls]
    assert parts[0]["history"] and parts[0]["tools"] and parts[0]["current"], parts
    assert parts[1]["tools"] > parts[0]["tools"] and parts[1]["skills"] > 0, parts
    assert parts[2]["tool_results"] > 0 and "旧消息" not in json.dumps(calls,ensure_ascii=False), parts
    print("QQ breakdown", parts)

asyncio.run(main())
'''
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script, str(Path(__file__).resolve().parents[2])],
        cwd=tmp_path, capture_output=True, text=True, timeout=90,
    )
    assert result.returncode == 0, result.stdout + result.stderr
