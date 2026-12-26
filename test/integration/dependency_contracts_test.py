# ruff: noqa: S101
"""Run dependency contracts in fresh interpreters, outside unit-test module stubs."""

import subprocess
import sys
from pathlib import Path

import pytest


def test_quoted_images_reach_deepseek_as_supported_encoded_images(tmp_path):
    script = r'''
import asyncio
import base64
import sys
from io import BytesIO
from types import SimpleNamespace
sys.path.insert(0, sys.argv[1])

import nonebot
nonebot.init(driver="nonebot.drivers.fastapi:Driver", log_level="WARNING")
nonebot.require("nonebot_plugin_alconna")
from PIL import Image
import json
import httpx2
from unittest.mock import patch
from pydantic_ai.models import ModelRequestParameters
from utils.agents.pydantic_messages import _messages
from utils.agents.transcript import TurnMessage
from utils.llm_factory import create_agent_model
from plugins.agent import reply_context
from datetime import UTC, datetime
from plugins.agent.adapters.qq import QqMessageAdapter
from utils.agent_context import AgentContext
from utils.agent_protocol import AgentRequest
from utils.agents.media_inputs import MediaInputs
from utils.agents.neutral_core import _current_message
from utils.agents.pydantic_runtime import _ModelInput
from utils.configs import EnvConfig
from utils.database import MessageDatabase
from plugins.agent.message_normalizer import NORMALIZED_VERSION, segments_to_raw_json

model_name = "deepseek-v4-flash-vision-exp"
EnvConfig.ADVAN_MODEL = model_name
EnvConfig.ADVAN_MODEL_CAPABILITIES = ["vision"]
models = [create_agent_model(model_name, provider) for provider in ("deepseek", "deepseek_responses")]
requests = []

async def capture(client, request, **kwargs):
    requests.append(json.loads(request.content))
    if request.url.path.endswith("/responses"):
        response = {"id":"resp1","created_at":0,"object":"response","model":model_name,"status":"completed","output":[
            {"type":"message","id":"msg1","role":"assistant","status":"completed",
             "content":[{"type":"output_text","text":"ok","annotations":[]}]}]}
    else:
        response = {"id":"chat1","object":"chat.completion","created":5,"model":model_name,
                    "choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}]}
    return httpx2.Response(200, json=response, request=request)


database = MessageDatabase()
event = SimpleNamespace(self_id="999", data=SimpleNamespace(message_scene="group", peer_id=123))

async def run():
    sequence = 0
    for image_format in ("BMP", "TIFF", "AVIF", "PNG", "JPEG", "GIF", "WEBP"):
        data = BytesIO()
        Image.new("RGB", (4, 4), "red").save(data, format=image_format)
        original = data.getvalue()
        for source in ("cache", "remote", "forward"):
            sequence += 1
            segment = {"type": "image", "data": {"temp_url": "https://example.test/quoted"}}
            segments = [segment] if source != "forward" else [
                {"type": "forward", "data": {"forward_id": "forward-1"}}
            ]
            fetched = []
            async def get(url):
                fetched.append(url)
                return SimpleNamespace(content=original)
            async def get_message(**kwargs):
                return SimpleNamespace(segments=segments)
            async def get_forwarded_messages(**kwargs):
                return [SimpleNamespace(segments=[segment], sender_name="Alice")]
            reply_context.get_http_client = lambda _name: SimpleNamespace(get=get)
            bot = SimpleNamespace(get_message=get_message, get_forwarded_messages=get_forwarded_messages)
            stored = await database.insert(
                time=sequence, msg_id=sequence, user_id=111, group_id=123, user_name="Alice",
                bot_user_id=999, role="user", content="[图片]", normalized_version=NORMALIZED_VERSION,
                normalized_status="complete",
                raw_segments_json=segments_to_raw_json(segments) if source != "forward" else None,
            )
            if source == "cache":
                await database.insert_images(sequence, 111, 123, [original], message_id=stored.message_id)
            payload, images = await reply_context.build_reply_context(bot, event, sequence, 123, database)
            assert images == [original], (image_format, source)
            assert bool(fetched) == (source != "cache")
            current = QqMessageAdapter(999).text_message(
                message_id=sequence+1, group_id=123, user_id=222, user_name="Bob",
                text="解释引用图片", created_at=datetime.now(UTC),
                quoted_payload=payload, quoted_images=images,
            )
            inbound = AgentRequest("request", current, (), "group-123", frozenset(), "qq")
            request = _ModelInput([TurnMessage.from_input(_current_message(inbound))],
                TurnMessage(role="system", content="inspect"), [], AgentContext())
            filtered = MediaInputs(model_name, role="advanced", max_bytes=1024*1024, max_images=4).prepare_request(request)
            for model in models:
                view = SimpleNamespace(model=model, messages=filtered.messages,
                    tools=[], system_message=TurnMessage(role="system",content="inspect"))
                with patch.object(httpx2.AsyncClient, "send", capture):
                    await model.request(_messages(view), model.settings, ModelRequestParameters())
                request = requests.pop()
                outgoing = request.get("messages", request.get("input"))[-1]
                assert outgoing["role"] == "user"
                parts = outgoing["content"]
                image = next(part for part in parts if part["type"] in {"image_url", "input_image"})
                url = image["image_url"]
                if isinstance(url, dict):
                    url = url["url"]
                header, encoded = url.split(",", 1)
                assert header in {
                    "data:image/jpeg;base64", "data:image/png;base64",
                    "data:image/gif;base64", "data:image/webp;base64",
                }, (image_format, source, header)
                decoded = base64.b64decode(encoded)
                with Image.open(BytesIO(decoded)) as actual:
                    assert actual.format in {"JPEG", "PNG", "GIF", "WEBP"}
                    actual.load()
                if image_format in {"PNG", "JPEG", "GIF", "WEBP"}:
                    assert decoded == original

asyncio.run(run())
'''
    result = subprocess.run(  # noqa: S603 - fixed script and repository path
        [sys.executable, "-c", script, str(Path(__file__).resolve().parents[2])],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_real_harness_skill_and_media_artifact(tmp_path):
    script = r'''
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, sys.argv[1])
import nonebot
nonebot.init(driver="nonebot.drivers.fastapi:Driver", log_level="WARNING")
nonebot.require("nonebot_plugin_alconna")

from test.integration.scripted_model import answer, scripted_model, pai
from utils.tool_registry import ToolResult, tool
from nonebot_plugin_alconna import UniMessage
from utils.agents import cognitive
from utils.agents.runtime import conversation_workspace_key
from utils.configs import EnvConfig

seen = []

@tool
def illustration() -> tuple[str, UniMessage]:
    """Return a locally generated image for the dependency contract."""
    return ToolResult("image ready", UniMessage.image(raw=b"contract-image"))

model = scripted_model(observe=lambda names, parts: seen.append(parts), responses=[
    answer(content="", tool_calls=[{"name": "illustration", "args": {}, "id": "image-1"}]),
    answer(content="contract completed"),
])
cognitive.create_agent_model = lambda **kwargs: model
cognitive.agent_tools = SimpleNamespace(restricted_tools=[])
EnvConfig.ADVAN_MODEL = "contract-model"
EnvConfig.AGENT_JOB_TIMEOUT_SECONDS = 30
agent = object.__new__(cognitive.ChatEngine)
agent.tools = [illustration]
agent.document_subagent = None
agent.working_dir = str(Path.cwd() / "sandbox")
agent.load_system_prompt = lambda group_id: "Answer the current request."

result = asyncio.run(agent.chat_agent(
    [{"role": "user", "content": "Create an illustration."}],
    user_id="contract", user_name="Contract", pinned_skills=("rich-markdown",),
))
assert not result.get("error"), result
assert result["status"] == "success", result
assert result["response"]["messages"][-1].text == "contract completed", result
assert result["artifacts"][0].kind == "image", result
assert result["artifacts"][0].data == b"contract-image", result
assert len(seen) == 2, seen
skill_body = (Path(sys.argv[1]) / "skills" / "rich-markdown" / "SKILL.md").read_text(encoding="utf-8").split("---", 2)[2].strip()
for messages in seen:
    pinned = [m for m in messages if isinstance(m, pai.UserPromptPart) and 'name="rich-markdown"' in str(m.content)]
    assert len(pinned) == 1, messages
    assert "/skills/rich-markdown/SKILL.md" in pinned[0].content
    assert skill_body in pinned[0].content.replace("\r\n","\n"), pinned[0]
    assert all(p.tool_name != "read_file" for p in messages if isinstance(p, pai.ToolCallPart))
workspace_key = conversation_workspace_key("contract", None)
assert (Path(agent.working_dir) / "memory" / workspace_key / "SOUL.md").is_file()
'''
    result = subprocess.run(  # noqa: S603 - fixed script and repository path
        [sys.executable, "-c", script, str(Path(__file__).resolve().parents[2])],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.agent_eval
@pytest.mark.usefixtures("offline_agent_eval")
def test_real_news_agent_uses_json_contract_and_checks_evidence(tmp_path):
    script = r'''
import asyncio
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, sys.argv[1])
import pytest
from unittest.mock import patch
from test.integration.scripted_model import scripted_model, pai
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.native_tools import WebSearchTool, WebFetchTool
from plugins.news import editor
from plugins.news.repository import NewsRepository
from plugins.news.schemas import Article, Edition, NewsPayload
from plugins.news.service import NewsService
from utils.agents import cognitive, pydantic_runtime
from utils.agents.runtime_gateway import HyperBotRuntime
from utils.configs import EnvConfig

EnvConfig.ADVAN_MODEL = "deepseek-flash"
EnvConfig.ADVAN_MODEL_PROVIDER = "deepseek_responses"
EnvConfig.SYSTEM_PROMPT = "QQ-only persona for {name}"
agent = object.__new__(cognitive.ChatEngine)
agent.working_dir = str(Path.cwd() / "sandbox")
editor.HyperBotRuntime = lambda: HyperBotRuntime(agent)

def news_model(research, text):
    def observe(names, messages):
        system = messages[0].content
        assert "符合请求中 schema 的一个 JSON 对象" in system
        assert "完全缺少合格证据时返回 `{}`" in system
        assert system.count("不要在输出中使用 Markdown 链接。") == 1
        assert "QQ-only persona" not in system and "直接返回聊天正文" not in system
        assert "<workspace_soul>" not in system
        assert ("本轮可用 DeepSeek 服务端联网" in system) is research
        task, pinned = [m for m in messages if isinstance(m, pai.UserPromptPart)
                        and not str(m.content).startswith("<system>Budget remaining:")]
        data = json.loads(task.content)
        assert data["mode"] == ("research" if research else "revision")
        assert ("articles" in data) is not research
        assert "schema" not in data
        assert system.count(json.dumps(NewsPayload.model_json_schema(), ensure_ascii=False)) == 1
        assert 'name="daily-news"' in pinned.content
        assert "`mode=revision` 时，只使用给定的 `articles` 修订" in pinned.content
    parts = []
    if research:
        for name, record in [(WebSearchTool.kind, search), (WebFetchTool.kind, read)]:
            parts.extend([
                pai.NativeToolCallPart(name, record["action"], tool_call_id=name),
                pai.NativeToolReturnPart(name, {k:v for k,v in record.items() if k != "action"}, tool_call_id=name,
                    provider_details={"deepseek_web_tool":{"kind":record["kind"]}}),
            ])
    return scripted_model([pai.ModelResponse(parts=[*parts, pai.TextPart(text)])], observe=observe)

now = datetime(2026, 11, 20, 12, tzinfo=UTC)
edition = Edition("test", now, namespace="test")
cfg = SimpleNamespace(
    target_stories=1, min_stories=1, queries=["test"], generation_timeout=30, max_generation_attempts=1,
)
news = editor.NewsEditor(cfg, research_agent=True)
url = "https://example.com/evidence"
quote = "The city opened its new public library."
search = {
    "type": "web_search_call", "status": "completed", "kind": "search",
    "action": {"type": "search", "sources": [{
        "url": url, "title": "Library opened", "snippet": f"{quote} The reading room opens next week.",
        "published_at": (now - timedelta(hours=1)).isoformat(),
    }]},
}
read = {"type": "web_search_call", "status": "completed", "kind": "read_link",
        "action": {"type": "open_page"}, "page": {"url": url}}

def draft(source, evidence_quote):
    return NewsPayload(top_stories=[{
        "title": "Library opened", "category": "Local", "summary": quote,
        "evidence": [{"article_id": source, "quote": evidence_quote}],
    }], worth_reading=[])

async def main():
    for case, source, evidence_quote in (
        ("accepted", url + "?utm_source=eval", quote),
        ("missing-source", "https://example.com/unknown", quote),
        ("fabricated-quote", url, "The town opened a new airport."),
    ):
        repo = NewsRepository(Path(f"{case}.db"))
        await repo.initialize()
        service = NewsService(repo, None, news, cfg)
        model = news_model(True, draft(source, evidence_quote).model_dump_json())
        cognitive.create_agent_model = lambda **_: model
        if case != "accepted":
            with pytest.raises(ValueError, match="missing or fabricated evidence quote"):
                await service.generate_report(edition)
            report = await repo.get(edition.report_id)
            assert report["status"] == "failed" and report["payload"] is None
            continue
        report = await service.generate_report(edition)
        assert report["status"] == "ready"
        article, = [Article.model_validate(item) for item in report["evidence"]]
        assert article.url == url
        expected = draft(article.article_id, quote)
        assert NewsPayload.model_validate(report["payload"]) == expected

        model = news_model(False, expected.model_dump_json())
        assert await news.edit(edition, [article]) == expected

        # A bad draft keeps the search evidence, without an SDK output retry.
        model = news_model(True, "untrusted preamble " + expected.model_dump_json())
        found, invalid = await news.research_and_edit(edition)
        assert invalid is None and [item.url for item in found] == [url]
        model = news_model(False, "{}")
        with pytest.raises(ValueError, match="revised draft"):
            await news.edit(edition, found)

        for method, mode in (("json_mode", "prompted"), ("json_schema", "native")):
            attempts = []

            async def revise(messages, info):
                params = info.model_request_parameters
                assert params.output_mode == mode and params.output_object is not None
                assert not info.function_tools and not params.native_tools and not params.output_tools
                attempts.append(mode)
                if len(attempts) == 1:
                    return pai.ModelResponse(parts=[pai.TextPart('{"top_stories":[')], finish_reason="length")
                return pai.ModelResponse(parts=[pai.TextPart(expected.model_dump_json())])

            model = FunctionModel(revise, model_name="contract-model")
            with patch.object(pydantic_runtime, "structured_output_options", return_value={"method": method}):
                with pytest.raises(ValueError, match="revised draft"):
                    await news.edit(edition, found)
                assert attempts == [mode]
                assert await news.edit(edition, found) == expected
                assert attempts == [mode, mode]

asyncio.run(main())
'''
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script, str(Path(__file__).resolve().parents[2])],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_real_milky_13_adapter_and_tool_schemas(tmp_path):
    script = r'''
import asyncio
import sys
from base64 import b64decode
sys.path.insert(0, sys.argv[1])

from nonebot.adapters.milky import Bot
from nonebot.adapters.milky.event import EVENT_CLASSES, GroupDisbandEvent, MessageEvent
from tools import milky_message, milky_file

event = MessageEvent.model_validate({
    "time": 123, "self_id": 999,
    "data": {"message_scene": "friend", "peer_id": 456, "message_seq": 1,
             "sender_id": 456, "time": 123,
             "segments": [{"type": "markdown", "data": {"content": "# hello"}}]},
})
assert event.data.segments[0]["data"]["content"] == "# hello"
assert event.message[0].type == "markdown"
assert EVENT_CLASSES["group_disband"] is GroupDisbandEvent
from utils.agents.pydantic_tools import native_tool
def parameters(tool):
    return native_tool(tool, None).tool_def.parameters_json_schema

assert "context" not in parameters(milky_file.persist_group_file)["properties"]
assert "is_self_send" in parameters(milky_file.get_private_file_download_url)["properties"]
schema = parameters(milky_message.send_plain_text)
assert set(schema["properties"]) == {"text", "file_title"}
assert schema["required"] == ["text"]
assert not hasattr(milky_message, "send_forwarded_message")
assert milky_message.get_forwarded_messages.name == "get_forwarded_messages"

calls = []
class ContractBot(Bot):
    async def call_api(self, api, **data):
        return await getattr(type(self), api)(self, **data)

    async def _call(self, action, data):
        uri = data["file_uri"]
        assert uri.startswith("base64://")
        peer_id = data.get("group_id", data.get("user_id"))
        calls.append((action, peer_id, data["file_name"], b64decode(uri.removeprefix("base64://"), validate=True)))
        return {"file_id": "txt-id"}

bot = ContractBot(None, "999", None)
milky_message.require_qq_bot = lambda context: bot
async def run():
    article = "长文\n" * 500
    for context, args in (
        ({"group_id": 789}, {"text": article, "file_title": "文章全文"}),
        ({"user_id": 456}, {"text": article}),
    ):
        from utils.agent_context import AgentContext
        result = await milky_message.send_plain_text(**args, context=AgentContext(**context))
        assert "file_id=txt-id" in result
    assert calls == [
        ("upload_group_file", 789, "文章全文.txt", article.encode("utf-8")),
        ("upload_private_file", 456, "长文本.txt", article.encode("utf-8")),
    ]
asyncio.run(run())
'''
    result = subprocess.run(  # noqa: S603 - fixed script and repository path
        [sys.executable, "-c", script, str(Path(__file__).resolve().parents[2])],
        cwd=tmp_path, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
