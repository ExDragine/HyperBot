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

from utils.agents.assistant import assistant_agent
from utils.agents.usage import collect_run_usage
from utils.configs import EnvConfig
from utils.decision import LLMDecisionProvider
from utils.reverse_geocode import reverse_geocode
from utils.signal_llm import DecisionLLM, SignalLLM
from utils.structured_llm import structured_call

class Answer(BaseModel):
    value: int

def unexpected(*args, **kwargs):
    raise AssertionError("legacy model or agent used")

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
    EnvConfig.AGENT_RUNTIME = "pydantic_ai"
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
                                       invoke_config={"configurable":{"user_id":"123"}}, return_result=True)
        assert [m.type for m in result["messages"]] == ["human", "ai", "tool", "ai"]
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

with patch.object(httpx2.AsyncClient,"send",send), patch("utils.llm_factory.create_llm", unexpected), \
     patch("utils.signal_llm.create_llm", unexpected), patch("utils.agents.assistant.create_agent", unexpected), \
     patch("utils.agents.assistant.create_llm", unexpected), patch("utils.reverse_geocode.create_llm", unexpected):
    asyncio.run(main())
'''
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script, str(Path(__file__).resolve().parents[2])],
        cwd=tmp_path, capture_output=True, text=True, timeout=90,
    )
    assert result.returncode == 0, result.stdout + result.stderr
