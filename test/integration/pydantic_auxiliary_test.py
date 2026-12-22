# ruff: noqa: S101
"""Offline wire checks for native auxiliary calls and validated decisions."""

import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.usefixtures("offline_agent_eval")
def test_native_auxiliary_calls_and_decisions(tmp_path):
    (tmp_path / "env.toml").write_text('config_version=2\n[agent]\nruntime="pydantic_ai"\n', encoding="utf-8")
    script = r'''
import asyncio
import json
import sys
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])

import httpx2
import pytest
from pydantic import BaseModel
from pydantic_ai import RunContext, Tool
from pydantic_ai.exceptions import UsageLimitExceeded

from utils.agents.assistant import assistant_agent
from utils.agents.usage import collect_run_usage
from utils.agent_context import AgentContext
from utils.configs import EnvConfig
from utils.decision import LLMDecisionProvider
from utils.reverse_geocode import reverse_geocode
from utils.signal_llm import DecisionLLM, SignalLLM
from utils.structured_llm import structured_call
from utils.tool_registry import ToolFailure, tool

class Answer(BaseModel):
    value: int

calls = []
replies = []
async def send(client, request, **kwargs):
    body = json.loads(request.content)
    calls.append(body)
    reply = replies.pop(0)
    message = {"role":"assistant", "content":reply}
    if isinstance(reply, dict):
        function = body["tools"][0]["function"]
        message.update(content=None, tool_calls=[{"type":"function","id":"lookup-1","function":{
            "name":function["name"], "arguments":json.dumps(reply)}}])
    response = {"id":"chat1", "object":"chat.completion", "created":5, "model":body["model"],
                "choices":[{"index":0, "message":message, "finish_reason":"tool_calls" if isinstance(reply, dict) else "stop"}],
                "usage":{"prompt_tokens":10,"completion_tokens":4,"total_tokens":14}}
    return httpx2.Response(200, json=response, request=request)

async def lookup(ctx: RunContext, value: int) -> str:
    assert ctx.deps.user_id == "123"
    return "trusted-result-" + str(value)

async def main():
    EnvConfig.DECISION_MODEL = EnvConfig.SIGNAL_MODEL = "deepseek-v4-flash"
    EnvConfig.DECISION_MODEL_PROVIDER = EnvConfig.SIGNAL_MODEL_PROVIDER = "gate"
    EnvConfig.BASIC_MODEL = "gpt-4o"
    EnvConfig.BASIC_MODEL_PROVIDER = "worker"
    EnvConfig.LLM_PROVIDERS["gate"] = {"type":"deepseek", "api_mode":"chat_completions",
        "api_key":"fake", "decision_extra_body":{"thinking":{"type":"disabled"}}}
    EnvConfig.LLM_PROVIDERS["worker"] = {"type":"openai", "api_mode":"chat_completions", "api_key":"fake"}
    with collect_run_usage() as usage:
        decision = LLMDecisionProvider(max_retries=0)
        questions = {"reply":{"type":"choice","choices":["yes","no"]}}
        replies.append('result: {"answers":{"reply":{"type":"choice","choice":"yes"}}}')
        result = await decision.decide("should we respond?", questions)
        assert result.answers["reply"]["choice"] == "yes"
        assert calls[-1]["thinking"] == {"type":"disabled"}
        assert "tools" not in calls[-1] and "response_format" not in calls[-1]
        assert "answers" in str(calls[-1]["messages"])
        replies.append('{"answers":{"unasked":{"type":"choice","choice":"yes"}}}')
        with pytest.raises(ValueError):
            await decision.decide("untrusted", questions)
        assert len(calls) == 2
        replies.append('```json\n{"value":7}\n```')
        assert (await SignalLLM().structured("classify", "test", Answer)).value == 7
        client = DecisionLLM(model="gpt-4o", provider="worker", max_retries=0)
        for method in ("json_schema","json_mode","function_calling"):
            replies.append({"value":2} if method == "function_calling" else '{"value":2}')
            assert (await client.structured("classify", "test", Answer, method=method)).value == 2
            if method != "function_calling":
                assert calls[-1]["response_format"]["type"] == ("json_object" if method=="json_mode" else method)
        replies.append('{"value":8}')
        result = await structured_call(model="gpt-4o", provider="worker", schema=Answer, system_prompt="news",
                                       user_prompt="extract", timeout=5)
        assert result.value == 8
        replies.append("中文译文")
        assert await assistant_agent("translate", "document") == "中文译文"
        replies.append("东海")
        assert await reverse_geocode(30, 125) == "东海"
        replies.append('{"value":3}')
        result = await assistant_agent("classify", "question", response_format=Answer, return_result=True)
        assert result["structured_response"] == Answer(value=3)
        replies.extend([{"value":42}, "verified"])
        result = await assistant_agent("ask", "question", tools=[Tool(lookup)],
                                       context=AgentContext(user_id="123"), return_result=True)
        assert [m.role for m in result["messages"]] == ["user", "assistant", "tool", "assistant"]
        assert result["messages"][2].text == "trusted-result-42"
        assert result["messages"][-1].text == "verified"
        assert "trusted-result-42" in str(calls[-1]["messages"])
        assert not replies and len(calls) == 12
        assert all("thinking" not in request for request in calls[3:])
        snapshot = usage.snapshot()
        assert snapshot["model_calls"] == len(calls) and snapshot["input_tokens"] == 120, snapshot
        assert snapshot["tool_calls"] == 1, snapshot
        assert {"assistant","decision","signal"} <= {item["component"] for item in snapshot["models"]}
        assert "untrusted" not in str(snapshot)

    @tool
    async def local_lookup(value: int, context: AgentContext):
        assert context.user_id == "123" and value == 42
        return ToolFailure("查询已拒绝")

    for value, reason in (("private-token", "工具参数不合法"), (42, "查询已拒绝")):
        replies.extend([{"value": value}, "handled"])
        assert await assistant_agent("ask", "question", tools=[local_lookup], context=AgentContext("123")) == "handled"
        receipt = calls[-1]["messages"][-1]
        assert receipt["role"] == "tool" and reason in str(receipt)
        assert "private-token" not in str(receipt)

    EnvConfig.AGENT_TOOL_CALL_LIMIT = 1
    replies.extend([{"value": 42}, {"value": 42}])
    with pytest.raises(UsageLimitExceeded):
        await assistant_agent("ask", "question", tools=[local_lookup], context=AgentContext("123"))
    assert not replies

with patch.object(httpx2.AsyncClient, "send", send):
    asyncio.run(main())
'''
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script, str(Path(__file__).resolve().parents[2])],
        cwd=tmp_path, capture_output=True, text=True, timeout=90,
    )
    assert result.returncode == 0, result.stdout + result.stderr
