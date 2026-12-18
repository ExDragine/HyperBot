# ruff: noqa: S101
"""Exercise hosted tools through both runtimes and the OpenAI SDK."""

import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.usefixtures("offline_agent_eval")
@pytest.mark.parametrize("runtime", ["deepagents", "pydantic_ai"])
def test_official_gpt_hosted_tools_and_artifacts(tmp_path, runtime):
    script = r'''
import asyncio
import json
import sys
import time
sys.path.insert(0, sys.argv[1])

import httpx2
import nonebot
nonebot.init(driver="nonebot.drivers.fastapi:Driver", log_level="WARNING")
nonebot.require("nonebot_plugin_alconna")
from openai import AsyncOpenAI
from langchain.agents import create_agent
from langchain.agents.middleware import ProviderToolSearchMiddleware
from langchain_core.messages import HumanMessage
from langchain_core.tools import tool
from plugins.agent.adapters.qq import qq_artifact_messages
from utils.agent_context import FrontierRuntimeContext
from utils.agents.cognitive import FrontierCognitive
from utils.configs import EnvConfig
from utils.llm_factory import create_llm, provider_hosted_tools_middleware, native_web_search_middleware
from utils.paint_service import agent_paint_rate_limiter

name = "gpt-5.4"
provider = "official"
EnvConfig.reload({"config_version": 2, "providers": {provider: {
    "type": "openai", "api_mode": "responses", "base_url": "https://api.openai.com/v1",
    "api_key": "test-key", "file_search_vector_stores": {"group-123": ["vs_this"], "group-9": ["vs_other"]},
}}})
EnvConfig.PAINT_WHITELIST_MODE = False
EnvConfig.PAINT_RATE_LIMIT_MAX_REQUESTS = 1
EnvConfig.PAINT_BLACKLIST_PERSON_LIST = ["denied"]

@tool
def lookup() -> str:
    """Return the current local value."""
    return "42"

calls = []
downloads = []

def handle(request):
    if request.method == "GET":
        downloads.append(request.url.path)
        assert request.url.path == "/v1/containers/cn_current/files/cfile_report/content"
        return httpx2.Response(200, content=b"result")
    body = json.loads(request.content)
    calls.append(body)
    specs = {t["type"]: t for t in body["tools"]}
    assert specs["code_interpreter"]["container"] == {"type": "auto"}
    assert specs["file_search"]["vector_store_ids"] == ["vs_this"]
    assert {"web_search", "tool_search", "function"} <= specs.keys()
    assert body["store"] is False
    if len(calls) == 1:
        assert "image_generation" in specs
        if sys.argv[2] != "pydantic_ai":
            assert specs["image_generation"] == {"type":"image_generation"}
        output = [
            {"type": "image_generation_call", "id": "ig_1", "status": "completed", "result": "aW1hZ2U=", "output_format": "png"},
            {"type": "code_interpreter_call", "id": "ci_1", "container_id": "cn_current", "code": "print(42)", "status": "completed", "outputs": []},
            {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "lookup", "arguments": "{}"},
        ]
        if sys.argv[2] == "pydantic_ai":
            output[2:2] = [
                {"type": "tool_search_call", "id": "ts1", "execution": "server", "call_id": "find1",
                 "arguments": {"queries":["lookup"]}, "status":"completed"},
                {"type": "tool_search_output", "id": "out1", "execution": "server", "call_id": "find1",
                 "tools": [{"type":"function","name":"lookup","parameters":{"type":"object","properties":{}}}],
                 "status":"completed"},
            ]
    else:
        assert ("image_generation" in specs) is (len(calls) >= 4)
        annotation = {"type": "container_file_citation", "container_id": "cn_current", "file_id": "cfile_report",
                      "filename": "/mnt/data/report.txt", "start_index": 0, "end_index": 6}
        output = [{"type": "message", "id": "msg_done", "role": "assistant", "status": "completed",
                   "content": [{"type": "output_text", "text": "report", "annotations": [
                       annotation, annotation, {**annotation, "container_id": "cn_other"},
                   ]}]}]
    return httpx2.Response(200, json={"id": "resp_" + str(len(calls)), "object": "response",
        "status": "completed", "created_at": 0, "model": name, "output": output})

async def main():
    EnvConfig.AGENT_RUNTIME = sys.argv[2]
    middleware = provider_hosted_tools_middleware(name, provider, workspace_key="group-123")
    layers = [
        ProviderToolSearchMiddleware(searchable_tools=[lookup]),
        native_web_search_middleware(name, provider, user_text="", user_id="u1", bot_user_id=None),
        middleware,
    ]
    if sys.argv[2] == "pydantic_ai":
        from utils.agents.pydantic_runtime import run_pydantic
        from utils.agents.workspace import prepare_workspace

        async def invoke(request, context):
            _, memory_dir = prepare_workspace("sandbox", "group-123")
            return await run_pydantic(
                model=model, system_prompt="Test", tools=[lookup], skill_tools=[],
                middleware=layers[1:], native_search=True,
                state=request, context=context, config={}, document=None, memory_dir=memory_dir, profile="qq",
                allow_local_tools=True, reporter=None,
            )
    else:
        model = create_llm(name, provider, max_retries=0)
        invoke = create_agent(model, tools=[lookup], context_schema=FrontierRuntimeContext, middleware=layers).ainvoke
    async with AsyncOpenAI(api_key="test-key", base_url="https://api.openai.com/v1",
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handle))) as client:
        if sys.argv[2] == "pydantic_ai":
            from pydantic_ai.models.openai import OpenAIResponsesModel
            from pydantic_ai.providers.openai import OpenAIProvider
            model = OpenAIResponsesModel(name, provider=OpenAIProvider(openai_client=client),
                                         settings={"openai_store":False, "openai_include_raw_annotations":True})
        else:
            model.root_async_client = client
        request = {"messages": [HumanMessage("Make a chart and report")]}
        result = await invoke(request, context=FrontierRuntimeContext("u1", 123, None, "workspace"))
        assert len(calls) == 2
        assert any(i.get("type") == "function_call_output" and i.get("output") == "42" for i in calls[1]["input"])
        assert not agent_paint_rate_limiter.check("u1", now=time.time(), max_requests=1, window_seconds=600).allowed
        files = await FrontierCognitive.extract_artifacts(result)
        files.extend(await middleware.additional_artifacts(model, result["messages"]))
        assert [(f.kind, f.data, f.name) for f in files] == [("image", b"image", None), ("file", b"result", "report.txt")]
        picture, document = qq_artifact_messages(files)
        assert picture[0].raw == b"image" and document[0].name == "report.txt"
        assert len(downloads) == 1
        blocked = await invoke(request, context=FrontierRuntimeContext("denied", 123, None, "workspace"))
        assert not await middleware.additional_artifacts(model, [*result["messages"], *blocked["messages"]])
        assert len(downloads) == 1
        for _ in range(2):
            await invoke(request, context=FrontierRuntimeContext("text-only", 123, None, "workspace"))

asyncio.run(main())
'''
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script, str(Path(__file__).resolve().parents[2]), runtime],
        cwd=tmp_path, capture_output=True, text=True, timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr
