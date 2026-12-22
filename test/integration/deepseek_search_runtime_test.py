# ruff: noqa: S101
"""DeepSeek's native web tools and evidence round-trip through the real SDKs."""

import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.agent_eval
@pytest.mark.usefixtures("offline_agent_eval")
def test_deepseek_native_web_tools_round_trip_through_the_real_sdk(tmp_path):
    script = r"""
import asyncio
import json
import sys
sys.path.insert(0, sys.argv[1])
from httpx2 import AsyncClient, Response
from types import SimpleNamespace
from unittest.mock import patch
from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.tools import ToolDefinition
from utils.agents.transcript import TurnMessage
from utils.agents.pydantic_messages import _messages, _parameters, _project
from utils.configs import EnvConfig
from utils.llm_factory import create_agent_model, native_web_search_tools

EnvConfig.reload({"config_version": 2, "providers": {"deepseek_responses": {"api_key": "test-key"}}})

def handle(request):
    assert request.url.path == "/responses"
    payload = json.loads(request.content)
    local, = [t for t in payload["tools"] if t["type"] == "function"]
    search, read = [t for t in payload["tools"] if t["type"] != "function"]
    assert local["type"] == "function" and local["name"] == "local_lookup"
    assert search == {"type": "deepseek_web_search"}
    assert read == {"type": "deepseek_read_url"}
    assert payload["store"] is False
    url = "https://example.com/article"
    return Response(200, json={
        "id": "resp_test", "object": "response", "status": "completed", "created_at": 0,
        "model": "deepseek-flash", "output": [
            {"id": "search_test", "type": "web_search_call", "status": "completed", "kind": "deep_search",
             "action": {"type": "search", "queries": ["latest news"], "sources": [{
                 "type": "url", "url": url, "title": "Article", "snippet": "Verbatim search evidence",
                 "published_at": "2026-11-18T10:00:00Z",
             }]}},
            {"id": "read_test", "type": "web_search_call", "status": "completed", "kind": "read_link",
             "action": {"type": "open_page", "url": url}, "page": {"url": url}},
            {"id": "msg_test", "type": "message", "status": "completed", "role": "assistant",
             "content": [{"type": "output_text", "text": "Read and verified", "annotations": []}]},
        ],
    })

async def main():
    provider = "deepseek_responses"
    name = "deepseek-flash"
    from utils.providers.deepseek.agent_web import deepseek_web_calls
    async def send(client, req, **kwargs):
        response = handle(req)
        response.request = req
        return response
    model = create_agent_model(name, provider, hosted_web=True, max_retries=0)
    request = SimpleNamespace(model=model, messages=[TurnMessage(role="user", content="Find and read the original source")],
        tools=[ToolDefinition(name="local_lookup"), *({"type": kind} for kind in native_web_search_tools(name, provider))],
        system_message=TurnMessage(role="system", content="System"))
    with patch.object(AsyncClient, "send", send):
        response = await model.request(
            _messages(request), model.settings, _parameters(ModelRequestParameters(), request.tools),
        )
        result = _project(response, model.system)
    search, read = deepseek_web_calls(result)
    assert search["action"]["sources"][0]["snippet"] == "Verbatim search evidence"
    assert read["page"]["url"] == "https://example.com/article"
    assert result.text == "Read and verified"
    assert not result.tool_calls

asyncio.run(main())
"""
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script, str(Path(__file__).resolve().parents[2])],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.usefixtures("offline_agent_eval")
def test_deepseek_chat_completions_preserves_hosted_tools_citations_and_media(tmp_path):
    script = r"""
import asyncio
import json
import sys
sys.path.insert(0, sys.argv[1])
from httpx2 import AsyncClient, Response
from types import SimpleNamespace
from unittest.mock import patch
from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.tools import ToolDefinition
from utils.agents.transcript import TurnMessage
from utils.agents.pydantic_messages import _messages, _parameters, _project
from utils.agents.citations import cited_message
from utils.configs import EnvConfig
from utils.llm_factory import create_agent_model, native_web_search_tools
from utils.providers.deepseek.agent_web import deepseek_web_calls

EnvConfig.reload({"config_version": 2, "providers": {"deepseek": {"api_key": "test-key"}}})
NAME = "deepseek-flash"
URL = "https://example.com/source"
DATE = "2026-11-18T10:00:00Z"
ANNOTATIONS = [{"type": "url_citation", "url_citation": {
    "url": URL, "title": "Source", "start_index": 0, "end_index": 2,
}}]
STEPS = [{"index": 0, "reasoning_content": "earlier thinking", "calls": [
    {"id": "search_test", "index": 0, "type": "deepseek_web_search", "kind": "deep_search",
     "action": {"type": "search", "queries": ["latest news"]}, "status": "completed",
     "sources": [{"url": URL, "title": "Source", "snippet": "Verbatim evidence", "published_at": DATE}]},
    {"id": "read_test", "index": 1, "type": "deepseek_read_url", "kind": "read_link", "status": "completed",
     "action": {"type": "read_link", "url": URL}, "page": {"url": URL, "published_at": DATE},
     "signature": "encrypted-page"},
]}]
TOOL_CALL = {"id": "call_image", "type": "function", "function": {"name": "read_image", "arguments": "{}"}}
TOOL_IMAGE = {"type": "image_url", "image_url": {"url": "data:image/png;base64,aW1hZ2U="}}

def reply(body, finish="stop"):
    return Response(200, json={"id": "chatcmpl_test", "object": "chat.completion", "created": 1,
                               "model": NAME, "choices": [{"index": 0, "message": body, "finish_reason": finish}]})

async def run():
    seen = []

    def handle(request):
        assert request.url.path == "/chat/completions"
        payload = json.loads(request.content)
        seen.append(payload)
        function, = [t for t in payload["tools"] if t["type"] == "function"]
        search, read = [t for t in payload["tools"] if t["type"] != "function"]
        assert function["type"] == "function" and function["function"]["name"] == "read_image"
        assert search == {"type": "deepseek_web_search"} and read == {"type": "deepseek_read_url"}
        assert "reasoning_effort" not in payload
        if len(seen) == 1:
            assert not payload.get("stream")
            return reply({"role": "assistant", "content": "已查证。", "reasoning_content": "final reasoning",
                          "server_tool_calls": STEPS, "annotations": ANNOTATIONS, "tool_calls": [TOOL_CALL]}, "tool_calls")
        assistant = next(m for m in payload["messages"] if m.get("tool_calls"))
        tool_message = next(m for m in payload["messages"] if m["role"] == "tool")
        assert assistant.get("server_tool_calls") == STEPS, assistant
        assert assistant["reasoning_content"] == "final reasoning" and assistant["content"] == "已查证。"
        # Pydantic AI attaches the binary to a user message referencing the original tool result.
        assert "screenshot" in tool_message["content"] and tool_message["tool_call_id"] == "call_image"
        attachment = payload["messages"][-1]
        assert attachment["role"] == "user" and TOOL_IMAGE in attachment["content"]
        assert 'tool_call_id="call_image"' in str(attachment["content"])
        return reply({"role": "assistant", "content": "done"})

    model = create_agent_model(NAME, "deepseek", hosted_web=True, max_retries=0)
    request = SimpleNamespace(model=model, messages=[TurnMessage(role="assistant",content="Previous reply"),
        TurnMessage(role="user", content="Search and inspect the screenshot")],
        tools=[ToolDefinition(name="read_image"), *({"type": kind} for kind in native_web_search_tools(NAME, "deepseek"))],
        system_message=TurnMessage(role="system", content="System"))
    from pydantic_ai.messages import ModelRequest, ToolReturnPart
    live = []
    async def send(client, req, **kwargs):
        response = handle(req)
        response.request = req
        return response
    async def predict():
        if live:
            receipt = request.messages[-1]
            live.append(ModelRequest(parts=[ToolReturnPart(
                tool_name=receipt.name, tool_call_id=receipt.tool_call_id, content=receipt.content,
            )]))
        response = await model.request(
            _messages(request, live), model.settings, _parameters(ModelRequestParameters(), request.tools),
        )
        live.append(response)
        return _project(response, model.system)
    with patch.object(AsyncClient, "send", send):
        result = await predict()
        assert [(call["name"], call["id"]) for call in result.tool_calls] == [("read_image", "call_image")]
        text, sources = cited_message(result)
        assert text == "已查〔1〕证。" and [source.url for source in sources] == [URL]
        search, read = deepseek_web_calls(result)
        assert search["action"]["sources"][0]["published_at"] == DATE
        assert read["page"]["url"] == URL
        request.messages.extend([result, TurnMessage(role="tool", name="read_image", tool_call_id="call_image",
            content=[{"type":"text", "text":"screenshot"}, {"type":"image", "base64":"aW1hZ2U=", "mime_type":"image/png"}])])
        assert (await predict()).text == "done"
        assert len(seen) == 2

asyncio.run(run())
"""
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script, str(Path(__file__).resolve().parents[2])],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("provider", ["deepseek_responses", "deepseek", "deepseek_anthropic"])
@pytest.mark.usefixtures("offline_agent_eval")
def test_deepseek_native_web_failure_resumes_the_existing_agent_turn(tmp_path, provider):
    script = r"""
import asyncio
import json
import sys
from itertools import count
sys.path.insert(0, sys.argv[1])
from httpx2 import AsyncClient, Response
from unittest.mock import patch
from pydantic_ai.exceptions import ModelRequestRejectedError
from utils.agents.pydantic_runtime import run_pydantic
from utils.agents.workspace import prepare_workspace
from utils.tool_registry import tool
from tools.deepseek_search import deepseek_web_fetch, deepseek_web_search
from utils.agent_context import AgentContext
from utils.configs import EnvConfig
from utils.llm_factory import create_agent_model, native_web_search_middleware, native_web_search_tools

MODEL = "deepseek-flash"
PROVIDER = sys.argv[2]
CHAT = PROVIDER == "deepseek"
MESSAGES = PROVIDER == "deepseek_anthropic"
EnvConfig.reload({"config_version": 2, "providers": {name: {"api_key": "test-key"} for name in {
    PROVIDER, "deepseek_responses",
}}})
HOSTED = native_web_search_tools(MODEL, PROVIDER)
FAILED_SEARCH = {"id": "search_test", "type": "web_search_call", "status": "failed", "kind": "search",
                 "action": {"type": "search", "queries": ["verify"]}, "error": {"code": "unavailable"}}
ANSWER = {"id": "msg_test", "type": "message", "status": "completed", "role": "assistant",
          "content": [{"type": "output_text", "text": "Task continued", "annotations": []}]}
response_ids = count()

def response(*items, status="completed", error=None):
    if MESSAGES:
        if error:
            return Response(200, json={"type": "error", "error": {"type": "api_error", "message": "Generation failed"}})
        content, stop = [], "refusal" if status == "incomplete" else "end_turn"
        for item in items:
            if item["type"] == "web_search_call":
                content.extend([
                    {"type": "server_tool_use", "id": item["id"], "name": "deepseek_web_search", "kind": item["kind"],
                     "input": {"action": "search", "queries": item["action"]["queries"]}},
                    {"type": "web_search_tool_result", "tool_use_id": item["id"], "kind": item["kind"],
                     "content": [{"type": "web_search_tool_result_error", "error_code": item["error"]["code"]}]},
                ])
            elif item["type"] == "function_call":
                content.append({"type": "tool_use", "id": item["call_id"], "name": item["name"],
                                "input": json.loads(item["arguments"])})
                stop = "tool_use"
            else:
                content.append({"type": "text", "text": item["content"][0]["text"]})
        return Response(200, json={
            "id": f"msg_{next(response_ids)}", "type": "message", "role": "assistant", "model": MODEL,
            "content": content, "stop_reason": stop, "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 8},
        })
    if CHAT:
        if error:
            return Response(200, json={"error": {"type": "api_error", "message": "Generation failed"}})
        message = {"role": "assistant", "content": "", "reasoning_content": "fixture"}
        finish = "stop"
        for item in items:
            if item["type"] == "web_search_call":
                message["server_tool_calls"] = [{"index": 0, "reasoning_content": "", "calls": [
                    {**item, "type": "deepseek_web_search", "index": 0},
                ]}]
            elif item["type"] == "function_call":
                message["tool_calls"] = [{"id": item["call_id"], "type": "function", "function": {
                    "name": item["name"], "arguments": item["arguments"],
                }}]
                finish = "tool_calls"
            else:
                message["content"] = item["content"][0]["text"]
        if status == "incomplete":
            finish = "content_filter"
        return Response(200, json={
            "id": f"chatcmpl_{next(response_ids)}", "object": "chat.completion", "created": 0,
            "model": MODEL, "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        })
    return Response(200, json={"id": f"resp_{next(response_ids)}", "object": "response", "status": status, "created_at": 0,
                               "model": MODEL, "output": items, "error": error})

async def check(case):
    requests, executions, standalone_calls = [], [], []
    source_url = "https://example.com/article"

    @tool
    def local_action(value: str) -> str:
        'Perform the requested local action.'
        executions.append(value)
        return f"done: {value}"

    def local_call(name, arguments):
        return response({"id": f"fc_{name}", "type": "function_call", "name": name,
                         "call_id": f"call_{name}", "arguments": json.dumps(arguments)})

    def handle(request):
        payload = json.loads(request.content)
        requests.append(payload)
        step = len(requests)
        assert "previous_response_id" not in payload
        if not (CHAT or MESSAGES):
            assert payload["store"] is False
        input_key, output_key = ("messages", "content") if CHAT or MESSAGES else ("input", "output")
        assert [item["type"] for item in payload["tools"] if item.get("type") in HOSTED] == (
            list(HOSTED) if step <= 2 else []
        ), (case, step, [t.get("type") for t in payload["tools"]])
        expected_functions = {"local_action"} if step <= 2 else {
            "local_action", "deepseek_web_search", "deepseek_web_fetch",
        }
        declared = {item.get("function", item)["name"] for item in payload["tools"]
                    if item.get("type", "function") not in HOSTED}
        assert declared.intersection({"local_action", "deepseek_web_search", "deepseek_web_fetch"}) == expected_functions
        prompt = json.dumps([payload.get("system"), payload.get("instructions"),
                            *[m for m in payload[input_key] if m.get("role") in {"system","developer"}]], ensure_ascii=False)
        assert prompt.count("Original system prompt") == 1
        assert prompt.count("本轮可用 DeepSeek 服务端联网") == (1 if step <= 2 else 0), (case, step, prompt[-340:])
        assert prompt.count("DeepSeek 服务端搜索和网页读取暂不可用") == (0 if step <= 2 else 1)
        assert ("deepseek_web_fetch" in prompt) == (step > 2)
        if step == 1:
            return local_call("local_action", {"value": "first"})
        if step == 2:
            if case == "invalid_parameters":
                return Response(400, json={"error": {"message": "tools: deepseek_web_search rejected"}})
            if case == "unprocessable_parameters":
                return Response(422, json={"error": {"message": "Invalid tool parameters"}})
            if case == "failed_response":
                return response(FAILED_SEARCH, status="failed", error={"code": "server_error", "message": "Retry"})
            if case == "failed_call_with_answer":
                return response(FAILED_SEARCH, ANSWER)
            if case == "content_review":
                return Response(400, json={"error": {"message": "Content Exists Risk"}})
            if case in {"embedded_review", "embedded_auth"}:
                error = ({"type": "invalid_request_error", "message": "Content Exists Risk"}
                         if case == "embedded_review" else {"type": "authentication_error", "message": "Unauthorized"})
                return Response(200, json={"type": "error", "error": error})
            if case == "content_filter":
                return response(FAILED_SEARCH, status="incomplete")
            return response(FAILED_SEARCH)
        if step == 3:
            def history(body):
                return [item for item in body[input_key] if item.get("role") not in {"system", "developer"}]
            assert history(payload) == history(requests[1])
            return local_call("deepseek_web_search", {"query": "verify"})
        if step == 4:
            assert any(source_url in str(item.get(output_key, "")) for item in payload[input_key])
            return local_call("deepseek_web_fetch", {"url": source_url})
        assert step == 5
        assert any("verified page body" in str(item.get(output_key, "")) for item in payload[input_key])
        return response(ANSWER)

    def handle_standalone(request):
        assert request.headers["authorization"] == "Bearer test-key"
        operation = request.url.path
        standalone_calls.append(operation)
        if operation == "/v1/tools/search":
            assert json.loads(request.content)["query"] == "verify"
            return Response(200, json={"results": [{"title": "Article", "url": source_url,
                                                   "rerank_score": 2.0, "authority": 3}]})
        assert operation == "/v1/tools/fetch"
        assert json.loads(request.content) == {"url": source_url}
        return Response(200, json={"title": "Article", "content": "verified page body"})

    async def send(client, req, **kwargs):
        response = handle_standalone(req) if req.url.path.startswith("/v1/tools/") else handle(req)
        response.request = req
        return response

    workspace, memory = prepare_workspace("sandbox", "test-user")
    model = create_agent_model(MODEL, provider=PROVIDER, max_retries=0, hosted_web=True)
    with patch.object(AsyncClient, "send", send):
        try:
            result = await run_pydantic(
                model=model, tools=[local_action, deepseek_web_search, deepseek_web_fetch], skill_tools=[],
                system_prompt="Original system prompt", middleware=[native_web_search_middleware(MODEL, PROVIDER)],
                state={"messages":[{"role":"user","content":"Complete the task"}]},
                context=AgentContext("test-user", None, None, workspace), document=None,
                memory_dir=memory, profile="qq", allow_local_tools=True, reporter=None,
            )
        except ModelRequestRejectedError as exc:
            assert case in {"content_review", "embedded_review", "embedded_auth"}
            if case == "embedded_auth":
                assert type(exc).__name__ == "ModelAuthenticationError"
        else:
            assert case not in {"content_review", "embedded_review", "embedded_auth"}
            expected = "" if case == "content_filter" else "Task continued"
            assert result["messages"][-1].text == expected, (case, executions, result["messages"])
    if case in {"content_review", "content_filter", "failed_call_with_answer", "embedded_review", "embedded_auth"}:
        assert len(requests) == 2 and not standalone_calls
    else:
        assert len(requests) == 5 and standalone_calls == ["/v1/tools/search", "/v1/tools/fetch"]
    assert executions == ["first"]

async def main():
    for case in ("invalid_parameters", "unprocessable_parameters", "failed_response", "failed_call",
                 "failed_call_with_answer", "content_review"):
        await check(case)
    if CHAT or MESSAGES:
        await check("content_filter")
    if MESSAGES:
        await check("embedded_review")
        await check("embedded_auth")

asyncio.run(main())
"""
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script, str(Path(__file__).resolve().parents[2]), provider],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr
