# ruff: noqa: S101
"""Wire contract for DeepSeek's Anthropic-compatible hosted web tools."""

import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.usefixtures("offline_agent_eval")
def test_deepseek_messages_round_trips_web_tools_evidence_and_signatures(tmp_path):
    script = r"""
import asyncio
import json
import sys
sys.path.insert(0, sys.argv[1])
from httpx2 import AsyncClient, Response
from utils.agents.transcript import TurnMessage
from utils.agents.citations import cited_message
from utils.configs import EnvConfig
from utils.llm_factory import native_web_search_tools, provider_request_overrides
from utils.providers.deepseek.agent_web import deepseek_web_calls

NAME = "deepseek-flash"
PROVIDER = "deepseek_anthropic"
URL = "https://example.com/source"
DATE = "2026-11-18T10:00:00Z"
SEARCH_ID = "srvtoolu_ds_test"
READ_ID = "srvtoolu_rl_test"
EnvConfig.reload({"config_version": 2, "providers": {PROVIDER: {
    "api_key": "test-key", "title": {"enabled": True},
}}})

WEB_BLOCKS = [
    {"type": "server_tool_use", "id": SEARCH_ID, "name": "deepseek_web_search", "kind": "deep_search",
     "input": {"action": "search", "queries": ["latest news"]}, "caller": {"type": "direct"}},
    {"type": "server_tool_use", "id": READ_ID, "name": "deepseek_read_url", "kind": "read_link",
     "input": {"action": "read_link", "url": URL}, "caller": {"type": "direct"}},
    # Results can follow a different ordering from their matching calls.
    {"type": "web_fetch_tool_result", "tool_use_id": READ_ID, "kind": "read_link",
     "content": {"type": "web_fetch_result", "url": URL, "published_at": DATE,
                 "content": {"type": "document", "title": "Source",
                             "source": {"type": "text", "media_type": "text/plain", "data": ""}}},
     "signature": "encrypted-page"},
    {"type": "web_search_tool_result", "tool_use_id": SEARCH_ID, "kind": "deep_search",
     "content": [{"url": URL, "title": "Source", "snippet": "Verbatim evidence", "page_age": DATE,
                  "type": "web_search_result", "encrypted_content": "encrypted-result"}]},
]
CITATION = {"type": "web_search_result_location", "cited_text": "已查", "encrypted_index": "",
            "url": URL, "title": "Source"}
TOOL_USE = {"type": "tool_use", "name": "read_image", "id": "toolu_test", "input": {}}
USAGE = {"input_tokens": 10, "output_tokens": 8}

def body(content, stop):
    return {"id": "msg_test", "type": "message", "role": "assistant", "model": NAME,
            "content": content, "stop_reason": stop, "stop_sequence": None, "usage": USAGE}

async def run():
    seen = []

    def handle(request):
        assert request.url.path == "/anthropic/v1/messages"
        payload = json.loads(request.content)
        seen.append(payload)
        function, search, read = payload["tools"]
        assert function["name"] == "read_image" and "input_schema" in function
        assert search == {"type": "deepseek_web_search", "name": "deepseek_web_search"}
        assert read == {"type": "deepseek_read_url", "name": "deepseek_read_url"}
        assert payload["safety_check"] == {"level": "high"}
        assert payload["title"] == {"enabled": True}
        assert payload["metadata"] == {"user_id": "workspace-id"}
        if len(seen) == 1:
            text = [{"type": "text", "text": "已查", "citations": [CITATION]}, {"type": "text", "text": "证。"}]
            return Response(200, json=body([*WEB_BLOCKS, *text, TOOL_USE], "tool_use"))

        assistant, tool_message = payload["messages"][-2:]
        assert assistant["role"] == "assistant"
        raw = [block for block in assistant["content"] if block["type"] not in {"text", "tool_use"}]
        assert [block["kind"] for block in raw] == ["deep_search", "read_link", "read_link", "deep_search"]
        assert raw[1] == WEB_BLOCKS[1]
        assert raw[2]["tool_use_id"] == READ_ID and raw[2]["signature"] == "encrypted-page"
        assert raw[2]["content"]["content"]["source"] == {"type": "text", "media_type": "text/plain", "data": ""}
        assert "index" not in raw[2]
        tool_result, = tool_message["content"]
        assert tool_result["tool_use_id"] == "toolu_test"
        assert tool_result["content"][0]["source"] == {
            "type": "base64", "media_type": "image/png", "data": "aW1hZ2U=",
        }
        return Response(200, json=body([{"type": "text", "text": "done"}], "end_turn"))

    from types import SimpleNamespace
    from unittest.mock import patch
    from pydantic_ai.models import Model, ModelRequestParameters
    from pydantic_ai.tools import ToolDefinition
    from utils.agents.pydantic_messages import _messages, _parameters, _project
    from utils.llm_factory import create_agent_model
    model = create_agent_model(NAME, PROVIDER, hosted_web=True, max_retries=0, **provider_request_overrides(
        NAME, PROVIDER, user_id="workspace-id", cache_key="test",
    ))
    assert isinstance(model, Model)
    request = SimpleNamespace(model=model, messages=[TurnMessage(role="user", content="Search and read the source")],
        tools=[ToolDefinition(name="read_image"), *({"type": kind} for kind in native_web_search_tools(NAME, PROVIDER))],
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
        answer = await predict()
        check_evidence(answer)
        request.messages.extend([answer, TurnMessage(role="tool", content=[{"type": "image", "base64": "aW1hZ2U=", "mime_type": "image/png"}], tool_call_id="toolu_test",
            name="read_image")])
        assert (await predict()).text == "done"
    assert len(seen) == 2
def check_evidence(result):
    assert [(call["name"], call["id"]) for call in result.tool_calls] == [("read_image", "toolu_test")]
    text, sources = cited_message(result)
    assert text == "已查〔1〕证。" and [source.url for source in sources] == [URL], (text, sources)
    read, search = deepseek_web_calls(result)
    assert read["page"] == {"url": URL, "title": "Source", "published_at": DATE}
    assert search["action"]["sources"][0]["published_at"] == DATE
    assert search["action"]["sources"][0]["snippet"] == "Verbatim evidence"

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
    assert "Pydantic serializer warnings" not in result.stderr, result.stderr
