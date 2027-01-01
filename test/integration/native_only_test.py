# ruff: noqa: S101
"""Run the default Harness without graph packages or provider credentials."""

import asyncio
import os
import subprocess
import sys
import tempfile
import tomllib
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch


def test_dependency_lock_is_native_only():
    root = Path(__file__).resolve().parents[2]
    packages = tomllib.loads((root / "uv.lock").read_text(encoding="utf-8"))["package"]
    assert all(p["name"] != "hyperbot" for p in packages)
    removed = ("deepagents", "langchain", "langgraph", "langsmith", "agentevals")
    assert not [p["name"] for p in packages if p["name"].startswith(removed)]


def test_native_only():
    result = subprocess.run(  # noqa: S603
        [sys.executable, str(Path(__file__).resolve())],
        capture_output=True, text=True, timeout=90,
    )
    assert result.returncode == 0, result.stdout + result.stderr


class NoGraphImports:
    def find_spec(self, fullname, path, target=None):
        if fullname.startswith(("deepagents", "langchain", "langgraph", "langsmith")):
            raise ModuleNotFoundError(fullname)
        return


async def exercise():
    import nonebot

    import core

    assert Path(core.__file__).resolve().parent == Path(__file__).resolve().parents[2] / "core"

    nonebot.init(driver="nonebot.drivers.fastapi:Driver", log_level="WARNING")
    assert nonebot.load_plugin("plugins.agent") is not None
    assert nonebot.load_plugin("plugins.news") is not None
    from core.application.qq.qq_conversation import QqConversation

    assert callable(QqConversation)

    from pydantic import BaseModel
    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
    from pydantic_ai.models.function import FunctionModel

    from core.capabilities.tool_registry import LocalQuery, ToolSpec, tool
    from core.contracts.agent_context import AgentContext
    from core.contracts.transcript import TurnMessage
    from core.decision.decision_llm import DecisionLLM
    from core.runtime import cognitive
    from core.runtime.assistant import assistant_agent
    from tools import agent_tools

    assert {"get_paint", "get_login_info", "get_china_earthquake"} <= agent_tools.tool_metadata.keys()
    registered = [t for group in agent_tools.subagent_tools.values() for t in group]
    assert all(isinstance(t, (ToolSpec, LocalQuery)) for t in registered)
    assert {t.name for t in registered if isinstance(t, LocalQuery)} == {
        "monty_calculate",
        "get_available_china_radar_areas", "get_weekly_quota", "comet_information", "comet_list",
        "list_iching_hexagrams", "get_hexagram_detail", "list_tarot_spreads", "get_launches",
        "mars_weather", "solar_flare", "realtime_solarwind", "soho_realtime_solarwind",
        "get_china_earthquake", "get_usgs_significant_earthquakes",
        "get_recent_conversation", "search_messages", "get_history_messages",
        "get_group_info", "get_group_member_list", "get_group_member_info",
        "get_group_announcements", "get_group_essence_messages", "get_group_files",
    }

    executions = []

    @tool
    async def lookup(value: int, context: AgentContext) -> str:
        """Read a value with an injected identity."""
        executions.append((value, context.user_id))
        return f"observed-{value}"

    async def turn(*responses):
        calls = []
        answers = iter(responses)

        async def request(messages, info):
            calls.append(messages)
            assert "lookup" in {item.name for item in info.function_tools}
            return ModelResponse(parts=next(answers))

        model = FunctionModel(request)
        with patch.object(cognitive, "create_agent_model", return_value=model), \
             patch.object(cognitive, "detect_browser_capture_intent", return_value=set()), \
             patch.object(cognitive, "build_document_spec", return_value=None):
            result = await cognitive.ChatEngine().chat_agent(
                [{"role": "user", "content": "检查", "id": "qq:session:trigger:1"}],
                user_id="123", user_name="tester", tool_overrides=(lookup,),
                allow_native_web_search=False, include_messages=True,
            )
        return result, calls

    def call(index, value):
        return ToolCallPart("lookup", {"value": value}, tool_call_id=f"call-{index}")

    result, calls = await turn([call(i, i) for i in range(5)], [TextPart("done")])
    assert result["status"] == "success", result
    assert executions == [(i, "123") for i in range(5)]
    assert result["usage"]["model_calls"] == 2 and result["usage"]["tool_calls"] == 5
    assert all(isinstance(m, TurnMessage) for m in result["response"]["messages"])
    assert result["response"]["messages"][-1].text == "done"
    receipts = [p for m in calls[1] for p in m.parts if isinstance(p, ToolReturnPart)]
    assert [p.content for p in receipts] == [f"observed-{i}" for i in range(5)]
    executions.clear()
    result, calls = await turn([call(i, 9) for i in range(5)])
    assert result.get("error_code") == "repeated_tool_calls", result
    assert not executions and len(calls) == 1
    result, calls = await turn(*([call(i, 1)] for i in range(5)))
    assert result.get("error_code") == "repeated_tool_calls", result
    # Unclassified tools stop after three identical receipts. The parallel guard above runs before dispatch.
    assert len(calls) == 3 and executions == [(1, "123")] * 3

    class Decision(BaseModel):
        accepted: bool

    async def classify(messages, info):
        return ModelResponse(parts=[TextPart('{"accepted":true}')])

    with patch("core.runtime.pydantic_auxiliary.create_agent_model", return_value=FunctionModel(classify)):
        assert (await DecisionLLM().structured("classify", "hi", Decision, method="text_json")).accepted
        assert await assistant_agent("translate", "hi") == '{"accepted":true}'
    assert not any(name.startswith(("langchain", "langgraph", "langsmith", "deepagents")) for name in sys.modules)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    sys.meta_path.insert(0, NoGraphImports())
    with tempfile.TemporaryDirectory() as root, chdir(root):
        os.environ.update(NICKNAME='["HyperBot"]', HYPERBOT_CONFIG=str(Path(root, "env.toml")), PYTHON_DOTENV_DISABLED="1")
        Path("env.toml").write_text(
            'config_version=2\n[bot]\nsystem_prompt="You are {name}"\n[models]\nadvanced_model="contract-model"\n',
            encoding="utf-8",
        )
        Path("mcp.json").write_text("{}", encoding="utf-8")
        try:
            asyncio.run(exercise())
        finally:
            # Windows cannot remove the fixture database while a pooled handle is open.
            from core.infrastructure.database import get_engine

            get_engine().dispose()
