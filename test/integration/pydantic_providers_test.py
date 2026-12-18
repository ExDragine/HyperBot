# ruff: noqa: S101
"""Exercise the real provider SDKs and gateway with offline HTTP responses."""

import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.usefixtures("offline_agent_eval")
def test_pydantic_provider_protocols(tmp_path):
    (tmp_path / "env.toml").write_text('config_version=2\n[agent]\nruntime="pydantic_ai"\n', encoding="utf-8")
    script = r'''
import asyncio
import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])

import httpx2
from utils.tool_registry import tool, ToolContext, ToolSpec, ToolConfig
from langchain_core.tools import BaseTool
from pydantic_ai import RunContext, Tool
from pydantic_ai.models import Model
from tools import ModuleTools
from utils.agents import cognitive
from utils.agents.pydantic_tools import native_tool
from utils.configs import EnvConfig
from utils.llm_factory import create_agent_model
from utils.providers.deepseek.agent_web import deepseek_web_calls

calls, executions = [], []
source = {"type":"url","url":"https://example.org/article", "snippet":"search evidence", "title":"article"}
search = {"id":"search1","kind":"deep_search","status":"completed","action":{"type":"search","queries":["news"]}}

def unexpected(*args, **kwargs):
    raise AssertionError("legacy transport was called")

@tool
async def lookup(value: int, runtime: ToolContext, config: ToolConfig) -> str:
    """Look up a value."""
    executions.append((value, runtime.context.user_id, config["configurable"]["user_id"]))
    return "verified-tool-result"

async def native_lookup(ctx: RunContext, value: int) -> str:
    executions.append((value, ctx.deps.user_id, ctx.deps.user_id))
    return "verified-tool-result"

async def no_capture(_):
    return set()

async def send(client, request, **kwargs):
    if request.url.host == "proxy.example":
        assert request.headers["authorization"] == "Bearer api-key-not-set"
    body = json.loads(request.content)
    calls.append((request.url.host, request.url.path, body))
    model = body.get("model", "")
    if model == "deepseek-v4-flash" and "messages" in body and "test refusal" in str(body["messages"][-1]):
        return httpx2.Response(400, json={"error":{"message":"rejected","code":"content_filter"}}, request=request)
    if model == "local-model" and len(calls) == 2 and "test retry" in str(body["messages"]):
        return httpx2.Response(503, json={"error":{"message":"temporarily unavailable"}}, request=request)
    if model == "deepseek-flash" and len(calls) == 1:
        return httpx2.Response(400, json={"error":{"message":"web tools unavailable","code":"invalid_request_error"}},
                               request=request)
    if request.url.path.endswith("/chat/completions"):
        message = {"role":"assistant", "content":"ok"}
        if len(calls) == 1:
            name = "deepseek_web_fetch" if "guess" in str(body["messages"][-1]) else "lookup"
            message.update(content=None, reasoning_content="signed-thinking", tool_calls=[
                {"type":"function","id":"lookup1","function":{"name":name,"arguments":'{"value":42}'}}])
            if model == "deepseek-v4-flash":
                message["server_tool_calls"] = [{"index":0,"calls":[
                    {**search, "type":"deepseek_web_search","index":0,"sources":[source]}]}]
        response = {"id":"chat1", "object":"chat.completion", "created":5, "model":model,
                    "choices":[{"index":0, "message":message, "finish_reason":"tool_calls" if len(calls)==1 else "stop"}],
                    "usage":{"prompt_tokens":10,"completion_tokens":4,"total_tokens":14}}
    elif request.url.path.endswith("/responses"):
        response = {"id":"resp1","created_at":0, "object":"response","model":model,"status":"completed","output":[
            {"type":"message","id":"msg1","role":"assistant","status":"completed",
             "content":[{"type":"output_text","text":"ok","annotations":[]}]}]}
        if model == "deepseek-v4-flash":
            response["output"].insert(0, {**search, "type":"web_search_call",
                "action":{**search["action"],"sources":[source]}})
    elif request.url.path.endswith("/messages"):
        response = {"id":"msg1","type":"message","role":"assistant","model":model,
                    "content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn",
                    "usage":{"input_tokens":11,"output_tokens":7}}
        if body.get("stream"):
            events = [
                ("message_start", {"message":{**response, "content":[], "stop_reason":None}}),
                ("content_block_start", {"index":0, "content_block":{"type":"text", "text":""}}),
                ("content_block_delta", {"index":0, "delta":{"type":"text_delta","text":"ok"}}),
                ("content_block_stop", {"index":0}),
                ("message_delta", {"delta":{"stop_reason":"end_turn"}, "usage":{"output_tokens":7}}),
                ("message_stop", {}),
            ]
            data = "".join("event: "+e+"\ndata: "+json.dumps({"type":e, **v})+"\n\n" for e,v in events)
            return httpx2.Response(200, text=data, headers={"content-type":"text/event-stream"}, request=request)
    else:
        assert ":generateContent" in request.url.path, request.url.path
        response = {"candidates":[{"content":{"role":"model","parts":[{"text":"ok"}]},"finishReason":"STOP"}],
                    "usageMetadata":{"promptTokenCount":12,"candidatesTokenCount":5,"totalTokenCount":17}}
    return httpx2.Response(200, json=response, request=request)

async def main():
    EnvConfig.AGENT_RUNTIME = "pydantic_ai"
    os.environ["OPENAI_API_KEY"] = "unrelated-sdk-key"
    with patch("langchain_core.tools.tool", unexpected):
        registered = ModuleTools()
    assert {"set_group_name", "get_paint", "deepseek_ocr", "get_china_earthquake"} <= registered.tool_metadata.keys()
    for group in registered.subagent_tools.values():
        for item in group:
            assert isinstance(item, ToolSpec), item.name
            definition = native_tool(item, None).tool_def
            assert definition.name == item.name
            assert not {"runtime", "config", "state"} & definition.parameters_json_schema["properties"].keys(), item.name
    EnvConfig.AGENT_RUNTIME = "deepagents"
    legacy = ModuleTools()
    assert legacy.tool_metadata.keys() == registered.tool_metadata.keys()
    assert all(isinstance(t, BaseTool) for group in legacy.subagent_tools.values() for t in group)
    EnvConfig.AGENT_RUNTIME = "pydantic_ai"
    EnvConfig.ADVAN_MODEL_PROVIDER = "offline"
    EnvConfig.ADVANCED_REASONING_EFFORT = "medium"
    cognitive.PIIMiddleware = cognitive.ModelRetryMiddleware = unexpected
    cognitive.MediaInputMiddleware = cognitive.SessionHistoryMiddleware = unexpected
    cognitive.detect_browser_capture_intent = no_capture
    cognitive.agent_tools = SimpleNamespace(restricted_tools=[])
    agent = object.__new__(cognitive.FrontierCognitive)
    agent.tools = [lookup]
    agent.document_subagent = None
    agent.working_dir = "sandbox"
    agent.load_system_prompt = lambda group_id: "Use the current question"
    for kind, mode, name, host, suffix in [
        ("openai","chat_completions","local-model","proxy.example","/chat/completions"),
        ("openai","responses","gpt-5.4","api.openai.com","/responses"),
        ("deepseek","chat_completions","deepseek-v4-flash","api.deepseek.com","/chat/completions"),
        ("openai","responses","deepseek-v4-flash","api.deepseek.com","/responses"),
        ("anthropic","messages","claude-sonnet-4-6","api.anthropic.com","/messages"),
        ("google","generate_content","gemini-2.5-flash","google.example",":generateContent"),
    ]:
        calls.clear()
        executions.clear()
        agent.tools = [Tool(native_lookup, name="lookup")] if host == "proxy.example" else [lookup]
        EnvConfig.ADVAN_MODEL = name
        base = "https://" + host + ("/v1" if kind == "openai" and host != "api.deepseek.com" else "")
        EnvConfig.LLM_PROVIDERS["offline"] = {"type":kind, "api_mode":mode, "base_url":base, "api_key":"test-key"}
        if host == "proxy.example":
            del EnvConfig.LLM_PROVIDERS["offline"]["api_key"]
        native = create_agent_model(name, "offline", hosted_web=True)
        assert isinstance(native, Model), (name, type(native))
        result = await agent.chat_agent([{"role":"user", "content":"current question"}], user_id="123", user_name="Test", include_messages=True)
        assert result["status"] == "success", (name, result)
        assert calls and all(h == host and path.endswith(suffix) for h,path,_ in calls), calls
        assert result["response"]["messages"][-1].text == "ok", result
        assert result["usage"]["model_calls"] == len(calls)
        first = calls[0][2]
        if mode == "chat_completions":
            assert executions == [(42,"123","123")], (name, executions)
            assert len(calls) == 2 and result["usage"]["input_tokens"] == 20
            assert result["usage"]["tool_calls"] == 1
            assert "verified-tool-result" in str(calls[1][2]["messages"])
            fn = next(t["function"] for t in first["tools"] if t.get("function",{}).get("name") == "lookup")
            assert set(fn["parameters"]["properties"]) == {"value"}, fn
        if host == "api.deepseek.com":
            record, = [block for msg in result["response"]["messages"] for block in deepseek_web_calls(msg)]
            assert record["kind"] == "deep_search" and record["action"]["sources"] == [source], record
            assert first.get("user", first.get("user_id","")).startswith("frontier-agent-v1_user_")
            assert {"deepseek_web_search", "deepseek_read_url"} <= {t["type"] for t in first["tools"]}
            if mode == "chat_completions":
                assert first["reasoning_effort"] == "high", first
                assert "signed-thinking" in str(calls[1][2]["messages"]), calls[1][2]["messages"]
        if host == "api.openai.com":
            assert first["store"] is False and first["prompt_cache_key"].startswith("frontier-agent-v1:")
        if host == "proxy.example":
            assert not {"user", "user_id", "prompt_cache_key", "safety_check"} & first.keys()
            calls.clear()
            executions.clear()
            result = await agent.chat_agent([{"role":"user", "content":"test retry"}], user_id="123", user_name="Test")
            assert result["status"] == "success" and len(calls) == 3, result
            assert len(executions) == 1 and calls[1][2]["messages"] == calls[2][2]["messages"]
            assert result["usage"]["model_errors"] == 1, result["usage"]
        if host == "api.anthropic.com":
            assert first["cache_control"]["type"] == "ephemeral"

    # The web-only fallback must use the same SDK, identity and route.
    calls.clear()
    EnvConfig.ADVAN_MODEL = "deepseek-flash"
    EnvConfig.LLM_PROVIDERS["offline"] = {"type":"deepseek","api_mode":"chat_completions",
                                          "base_url":"https://api.deepseek.com", "api_key":"test-key"}
    result = await agent.chat_agent([{"role":"user", "content":"check news"}], user_id="123", user_name="Test")
    assert result["status"] == "success", result
    assert len(calls) == 2, len(calls)
    assert "deepseek_web_search" in {t["type"] for t in calls[0][2]["tools"]}
    assert "deepseek_web_search" not in {t["type"] for t in calls[1][2]["tools"]}
    assert calls[0][2]["user_id"] == calls[1][2]["user_id"]
    assert result["usage"]["model_calls"] == 2 and result["usage"]["model_errors"] == 1

    calls.clear()
    EnvConfig.ADVAN_MODEL = "deepseek-v4-flash"
    result = await agent.chat_agent([{"role":"user", "content":"test refusal"}], user_id="123", user_name="Test")
    assert result["error"] == "ModelInvalidRequestError", result
    assert len(calls) == 1, len(calls)

    # The hosted search middleware hid a native local function for this step.
    # A guessed name cannot grant access, even if registered with the Agent.
    calls.clear()
    executions.clear()
    EnvConfig.ADVAN_MODEL = "deepseek-v4-flash"
    agent.tools = [Tool(native_lookup, name="deepseek_web_fetch")]
    result = await agent.chat_agent([{"role":"user", "content":"guess"}], user_id="123", user_name="Test")
    assert result["status"] == "success", result
    assert not executions and len(calls) == 2
    assert "本轮未开放" in str(calls[1][2]["messages"]), calls[1][2]["messages"]

with patch.object(httpx2.AsyncClient, "send", send), patch.object(BaseTool, "ainvoke", unexpected), \
     patch("utils.llm_factory.create_llm", unexpected):
    asyncio.run(main())
'''
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script, str(Path(__file__).resolve().parents[2])],
        cwd=tmp_path, capture_output=True, text=True, timeout=90,
    )
    assert result.returncode == 0, result.stdout + result.stderr
