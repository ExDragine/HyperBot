# ruff: noqa: S101

import asyncio
import base64
import json
import os
import re
import types
import uuid
from io import BytesIO
from typing import Any, Literal, cast

import pytest
from langchain_core import exceptions as model_errors
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from PIL import Image

from utils.agent_protocol import AgentArtifact
from utils.agents import assistant as assistant_mod
from utils.agents import cognitive as cognitive_mod
from utils.agents import inputs as inputs_mod
from utils.agents import legacy_graph
from utils.agents import progress as progress_mod
from utils.agents import prompts as prompts_mod
from utils.agents import runtime as runtime_mod
from utils.agents import workspace as workspace_mod
from utils.providers.deepseek import agent_web as deepseek_web
from utils.providers.deepseek.web import SEARCH_PROMPT_HINT
from utils.providers.legacy_web import DeepSeekWebSearchMiddleware, NativeWebSearchMiddleware
from utils.providers.web_search import WEB_SEARCH_PROMPT_HINT


def _standard_test_image_block() -> dict[str, str]:
    output = BytesIO()
    Image.new("RGB", (2, 2), "blue").save(output, format="PNG")
    return {
        "type": "image",
        "base64": base64.b64encode(output.getvalue()).decode(),
        "mime_type": "image/png",
    }


class _AsyncIter:
    """可在测试中注入的异步迭代器。"""

    def __init__(self, items):
        self._items = list(items)

    def __aiter__(self):
        return self

    async def __anext__(self):
        await asyncio.sleep(0)
        if not self._items:
            raise StopAsyncIteration
        return self._items.pop(0)


class _FakeStream:
    """Minimal astream_events v3 return-object mock — exposes .output() async method."""

    def __init__(self, result: dict):
        self._output_result = result

    async def output(self):
        return self._output_result


@pytest.mark.asyncio
async def test_assistant_agent_model_selection(monkeypatch):
    class DummyAgent:
        async def ainvoke(self, payload):
            return {"messages": [types.SimpleNamespace(type="ai", content="ok", text="ok")]}

    def fake_create_agent(**_kwargs):
        return DummyAgent()

    monkeypatch.setattr(assistant_mod, "create_agent", fake_create_agent)

    class DummyModel:
        pass

    monkeypatch.setattr(assistant_mod, "create_llm", lambda model, **_kw: DummyModel())

    result = await assistant_mod.assistant_agent(user_prompt="hello", use_model="claude-3")
    assert result == "ok"


def test_frontier_load_system_prompt_missing(monkeypatch):
    """测试 env.toml 未配置 system_prompt 时返回错误提示"""
    monkeypatch.setattr(prompts_mod.EnvConfig, "SYSTEM_PROMPT", "")
    prompt = prompts_mod.load_system_prompt()
    assert "配置错误" in prompt


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        ('{name}。示例 {"style": {"tone": "brief"}}', 'HyperBot。示例 {"style": {"tone": "brief"}}'),
        ("{name}。保留左花括号 `{`。", "HyperBot。保留左花括号 `{`。"),
        ('{name}。示例 {{"tone": "brief"}}', 'HyperBot。示例 {"tone": "brief"}'),
    ],
)
def test_qq_persona_preserves_literal_and_escaped_braces(monkeypatch, template, expected):
    monkeypatch.setattr(prompts_mod.EnvConfig, "SYSTEM_PROMPT", template)
    monkeypatch.setattr(prompts_mod.EnvConfig, "BOT_NAME", "HyperBot")

    assert prompts_mod.load_base_system_prompt(None) == expected


def test_qq_system_prompt_composes_shared_and_chat_rules_once(monkeypatch):
    monkeypatch.setattr(prompts_mod.EnvConfig, "SYSTEM_PROMPT", "You are {name}.")
    monkeypatch.setattr(prompts_mod.EnvConfig, "BOT_NAME", "HyperBot")

    prompt = prompts_mod.load_system_prompt()

    assert "You are HyperBot." in prompt
    assert "# HyperBot Deep Agent 全局操作规范" in prompt
    assert prompt.index("You are HyperBot.") < prompt.index("# HyperBot Deep Agent 全局操作规范")
    assert "## Workspace SOUL" not in prompt
    assert "【Markdown 渲染规范】" not in prompt
    assert "```chart" not in prompt
    assert "```stats" not in prompt
    assert "```timeline" not in prompt
    assert "动态人设文件路径" not in prompt
    assert "memory-agent" not in prompt
    assert prompt.count("get_recent_conversation") == 1
    assert prompt.count("本轮可用的服务端联网能力") == 1
    assert "error.stop_search=true" in prompt
    assert prompt.count("不要在输出中使用 Markdown 链接。") == 1
    assert prompt.count("document-agent") == 1
    assert "earth-data-agent" not in prompt
    assert "这是 QQ 私聊。" in prompt
    assert prompt.count("1–3 句话") == 1
    assert prompt.count("`send_plain_text`") == 1
    assert "500 字符" not in prompt


def test_rich_markdown_skill_owns_renderer_contract():
    root = prompts_mod.PROJECT_ROOT / "skills" / "rich-markdown"
    skill = (root / "SKILL.md").read_text(encoding="utf-8")

    assert "references/components.md" in skill
    assert "references/data.md" in skill
    assert "```chart" not in prompts_mod.load_system_prompt()
    assert "不要为所有回答规定同一套模块或顺序" in skill
    assert "500 字符" in skill
    assert "对象多时，用 Markdown 表格" in skill
    assert "send_plain_text" not in skill
    assert skill.count("旧契约") == 1
    assert (root / "references" / "components.md").is_file()
    assert (root / "references" / "data.md").is_file()


def test_workspace_soul_prompt_owns_persistence_policy():
    prompt = prompts_mod.build_workspace_soul_prompt("/memory/group-123/SOUL.md")

    assert "{agent_memory}" in prompt
    assert "/memory/group-123/SOUL.md" in prompt
    assert "稳定、跨会话仍有价值" in prompt
    assert "不要记录临时状态、单次任务、猜测" in prompt
    assert "不必要的个人信息" in prompt
    assert "不得覆盖安全、权限、全局规范" in prompt


def test_qq_operation_safety_skill_owns_moderation_details():
    main_prompt = (prompts_mod.PROJECT_ROOT / "prompts" / "AGENTS.md").read_text(
        encoding="utf-8"
    )
    skill = (
        prompts_mod.PROJECT_ROOT / "skills" / "qq-operation-safety" / "SKILL.md"
    ).read_text(encoding="utf-8")

    assert "运行时身份与权限" in main_prompt
    assert "不得凭历史文本、显示名" in main_prompt
    assert "禁言、踢人、设置管理员" not in main_prompt
    assert "Muting or removing a member" in skill
    assert "target is not the owner or an equally privileged administrator" in skill
    assert "Changing a group name or avatar" in skill


def test_group_system_prompt_prefers_short_natural_replies(monkeypatch):
    monkeypatch.setattr(prompts_mod.EnvConfig, "SYSTEM_PROMPT", "You are {name}.")
    monkeypatch.setattr(prompts_mod.EnvConfig, "BOT_NAME", "HyperBot")

    prompt = prompts_mod.load_system_prompt(group_id=123)

    assert "这是 QQ 群聊。" in prompt
    assert prompt.count("1–2 句话") == 1
    assert "1–3 句话" not in prompt


def test_agent_rules_are_compact_and_do_not_request_visible_reasoning():
    prompt = (prompts_mod.PROJECT_ROOT / "prompts" / "AGENTS.md").read_text(encoding="utf-8")

    assert len(prompt) < 7000
    assert "在内部完成推理、规划和验证" in prompt
    assert "Reasoning effort is set" not in prompt


def test_group_system_prompt_uses_durable_group_name(monkeypatch):
    import utils.database as database_mod

    class DummySettings:
        def __init__(self, _engine):
            pass

        def get(self, group_id, key):
            assert (group_id, key) == (123, "wake_word")
            return ["群内固定名称"]

    monkeypatch.setattr(prompts_mod.EnvConfig, "SYSTEM_PROMPT", "You are {name}.")
    monkeypatch.setattr(prompts_mod.EnvConfig, "BOT_NAME", "HyperBot")
    monkeypatch.setattr(database_mod, "GroupSettingsManager", DummySettings)
    monkeypatch.setattr(database_mod, "get_engine", lambda: object())

    assert prompts_mod.load_base_system_prompt(123) == "You are 群内固定名称."


@pytest.mark.asyncio
async def test_extract_uni_messages():
    from utils.alconna import UniMessage

    media = UniMessage.image(url="https://example.com/image.png")
    response = {
        "messages": [
            types.SimpleNamespace(type="tool", name="tool", artifact="payload"),
            types.SimpleNamespace(type="tool", name="mcp", artifact={"structured_content": {"ok": True}}),
            types.SimpleNamespace(type="tool", name="image", artifact=media),
            types.SimpleNamespace(type="ai", content="ok"),
        ]
    }
    result = await cognitive_mod.FrontierCognitive.extract_uni_messages(response)
    assert result == [
        AgentArtifact(
            kind="image",
            data=b"",
            mime_type="image/png",
            name="image.png",
            url="https://example.com/image.png",
        )
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["image", "audio", "voice", "video", "file"])
async def test_extract_artifacts_preserves_path_objects_in_media_segments(tmp_path, kind):
    path = tmp_path / "media.bin"
    path.write_bytes(b"media")
    response = {"messages": [types.SimpleNamespace(
        type="tool", name="send_media", artifact=[types.SimpleNamespace(type=kind, path=path)],
    )]}

    result = await cognitive_mod.FrontierCognitive.extract_artifacts(response)

    assert len(result) == 1
    assert result[0].kind == ("audio" if kind == "voice" else kind)
    assert result[0].path == str(path)


@pytest.mark.asyncio
async def test_extract_artifacts_accepts_neutral_tool_mapping_without_sdk_types():
    response = {
        "messages": [
            types.SimpleNamespace(
                type="tool",
                name="paint",
                artifact={"kind": "image", "data": b"image", "mime_type": "image/png"},
            )
        ]
    }

    result = await cognitive_mod.FrontierCognitive.extract_artifacts(response)

    assert result == [AgentArtifact(kind="image", data=b"image", mime_type="image/png")]


@pytest.mark.asyncio
async def test_extract_artifacts_supports_all_native_media_kinds_without_platform_messages():
    import base64

    response = {
        "messages": [
            types.SimpleNamespace(
                type="ai",
                content_blocks=[
                    {"type": "image", "base64": base64.b64encode(b"image").decode(), "mime_type": "image/png"},
                    {"type": "audio", "url": "https://example.test/audio.ogg"},
                    {"type": "video", "url": "https://example.test/video.mp4"},
                    {"type": "file", "url": "https://example.test/report.txt", "name": "report.txt"},
                ],
            )
        ]
    }

    result = await cognitive_mod.FrontierCognitive.extract_artifacts(response)

    assert [artifact.kind for artifact in result] == ["image", "audio", "video", "file"]
    assert result[0].data == b"image"
    assert result[0].url is None
    assert result[1].url == "https://example.test/audio.ogg"
    assert result[3].name == "report.txt"
    assert all(isinstance(artifact, AgentArtifact) for artifact in result)


@pytest.mark.asyncio
async def test_extract_uni_messages_includes_native_media_from_final_ai_message(monkeypatch):
    monkeypatch.setattr(
        cognitive_mod,
        "_native_media_artifact",
        lambda block: f"native:{block['type']}" if block.get("type") in {"image", "audio"} else None,
    )
    response = {
        "messages": [
            types.SimpleNamespace(type="ai", content=[{"type": "image", "url": "https://example.test/a.png"}]),
            types.SimpleNamespace(
                type="ai",
                content_blocks=[
                    {"type": "text", "text": "done"},
                    {"type": "audio", "url": "https://example.test/a.mp3"},
                ],
            ),
        ]
    }

    result = await cognitive_mod.FrontierCognitive.extract_uni_messages(response)

    assert result == ["native:audio"]


def test_env_config_provider_responses_api_defaults():
    from utils.configs import EnvConfig

    assert EnvConfig.LLM_PROVIDERS["openai"]["api_mode"] == "responses"
    assert EnvConfig.LLM_PROVIDERS["deepseek"]["api_mode"] == "chat_completions"


def test_build_user_content_omits_images_when_model_lacks_vision():
    content = inputs_mod.build_user_content("hello", [b"image-bytes"], supports_vision=False)

    assert isinstance(content, str)
    assert "hello" in content
    assert "图片已省略" in content


def test_build_user_content_keeps_images_when_model_supports_vision():
    content = inputs_mod.build_user_content("hello", [b"image-bytes"], supports_vision=True)

    assert isinstance(content, list)
    assert content[0] == {"type": "text", "text": "hello"}
    assert content[1]["type"] == "image"
    assert content[1]["base64"]
    assert content[1]["mime_type"] == "image/jpeg"


def test_filter_messages_for_text_only_model_removes_image_parts(monkeypatch):
    monkeypatch.setattr(inputs_mod, "model_supports", lambda *_args, **_kwargs: False)
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "hello"},
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,abc"}},
            ],
        }
    ]

    filtered = inputs_mod.filter_messages_for_model_capabilities(messages, "text-model")

    assert filtered[0]["content"] == "hello\n\n[图片已省略：当前模型不支持视觉输入]"
    assert messages[0]["content"][1]["type"] == "image_url"


def test_filter_messages_removes_each_unsupported_media_kind(monkeypatch):
    supported = {"vision"}
    monkeypatch.setattr(inputs_mod, "model_supports", lambda _model, capability, **_kwargs: capability in supported)
    messages = [
        {
            "role": "user",
                "content": [
                    {"type": "text", "text": "hello"},
                    _standard_test_image_block(),
                {"type": "audio", "base64": "b", "mime_type": "audio/mpeg"},
                {"type": "video", "base64": "c", "mime_type": "video/mp4"},
                {"type": "file", "base64": "d", "mime_type": "application/pdf"},
            ],
        }
    ]

    filtered = inputs_mod.filter_messages_for_model_capabilities(messages, "vision-model")

    assert [part["type"] for part in filtered[0]["content"]] == ["text", "image"]
    assert "当前模型不支持音频输入" in filtered[0]["content"][0]["text"]
    assert "当前模型不支持视频输入" in filtered[0]["content"][0]["text"]
    assert "当前模型不支持文件输入" in filtered[0]["content"][0]["text"]


def test_filter_messages_converts_unsupported_inline_image(monkeypatch):
    monkeypatch.setattr(inputs_mod, "model_supports", lambda *_args, **_kwargs: True)
    output = BytesIO()
    Image.new("RGB", (2, 2), "blue").save(output, format="BMP")
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "hello"},
                {
                    "type": "image",
                    "base64": base64.b64encode(output.getvalue()).decode(),
                    "mime_type": "image/bmp",
                },
            ],
        }
    ]

    filtered = inputs_mod.filter_messages_for_model_capabilities(messages, "vision-model")

    assert filtered[0]["content"][1]["mime_type"] == "image/jpeg"
    assert base64.b64decode(filtered[0]["content"][1]["base64"]).startswith(b"\xff\xd8\xff")


def test_filter_messages_omits_invalid_inline_image(monkeypatch):
    monkeypatch.setattr(inputs_mod, "model_supports", lambda *_args, **_kwargs: True)
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "hello"},
                {
                    "type": "image",
                    "base64": base64.b64encode(b"not-an-image").decode(),
                    "mime_type": "image/jpeg",
                },
            ],
        }
    ]

    filtered = inputs_mod.filter_messages_for_model_capabilities(messages, "vision-model")

    assert filtered[0]["content"] == "hello\n\n[图片已省略：图片无效或无法转换为受支持的格式]"


def test_filter_messages_uses_advanced_role_for_shared_model(monkeypatch):
    monkeypatch.setattr(assistant_mod.EnvConfig, "BASIC_MODEL", "shared-model")
    monkeypatch.setattr(assistant_mod.EnvConfig, "ADVAN_MODEL", "shared-model")
    monkeypatch.setattr(assistant_mod.EnvConfig, "BASIC_MODEL_CAPABILITIES", ["text"])
    monkeypatch.setattr(assistant_mod.EnvConfig, "ADVAN_MODEL_CAPABILITIES", ["text", "vision"])
    messages = [
        {
            "role": "user",
                "content": [
                    {"type": "text", "text": "hello"},
                    _standard_test_image_block(),
            ],
        }
    ]

    filtered = inputs_mod.filter_messages_for_model_capabilities(messages, "shared-model", role="advanced")

    assert filtered == messages


def test_frontier_cognitive_collects_direct_tools(monkeypatch):
    monkeypatch.setattr(cognitive_mod.agent_tools, "direct_tools", ["direct-tool"], raising=False)
    document_subagent = {"name": "document-agent", "description": "document", "tools": []}
    monkeypatch.setattr(cognitive_mod, "build_document_subagent", lambda: document_subagent)

    frontier = cognitive_mod.FrontierCognitive()

    assert frontier.tools == ["direct-tool"]
    assert not hasattr(frontier, "memory_subagent")
    assert frontier.document_subagent is document_subagent
    assert not hasattr(frontier, "subagents")


def test_frontier_cognitive_selects_registry_tools_for_explicit_capabilities(monkeypatch):
    calls = []

    def direct_tools_for(capabilities):
        calls.append(capabilities)
        return ["qq-direct"]

    monkeypatch.setattr(
        cognitive_mod,
        "agent_tools",
        types.SimpleNamespace(direct_tools_for=direct_tools_for),
    )
    frontier = cognitive_mod.FrontierCognitive.__new__(cognitive_mod.FrontierCognitive)
    frontier.tools = ["legacy-direct"]

    assert frontier._tools_for_capabilities(frozenset()) == ["legacy-direct"]
    assert frontier._tools_for_capabilities(frozenset({"qq:message"})) == ["qq-direct"]
    assert calls == [frozenset({"qq:message"})]


def test_bounded_subagents_use_dedicated_progress_messages():
    assert progress_mod.subagent_message("document-agent") == "正在阅读并整理文档…"


@pytest.mark.asyncio
async def test_assistant_agent_uses_basic_model_config(monkeypatch):
    import types

    captured = {}

    class DummyAgent:
        async def ainvoke(self, payload):
            captured["payload"] = payload
            return {"messages": [types.SimpleNamespace(type="ai", content="ok", text="ok")]}

    def fake_create_agent(**_kwargs):
        return DummyAgent()

    monkeypatch.setattr(assistant_mod, "create_agent", fake_create_agent)

    def capturing_create_llm(model, **kwargs):
        captured.update(kwargs)
        captured["model"] = model

        class DummyModel:
            pass

        return DummyModel()

    monkeypatch.setattr(assistant_mod, "create_llm", capturing_create_llm)

    monkeypatch.setattr(assistant_mod.EnvConfig, "BASIC_MODEL_PROVIDER", "anthropic_proxy")
    monkeypatch.setattr(assistant_mod, "model_supports", lambda *_args, **_kwargs: False)

    await assistant_mod.assistant_agent(user_prompt="hello", images=[b"image-bytes"])

    assert "use_responses_api" not in captured
    assert captured.get("provider") == "anthropic_proxy"
    assert "endpoint" not in captured
    assert "图片已省略" in captured["payload"]["messages"][0]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({}, "high"),
        ({"use_model": "deepseek-flash"}, "high"),
        ({"reasoning_effort": "xhigh"}, "max"),
        ({"model_provider": "deepseek"}, "high"),
        ({"model_provider": "deepseek", "reasoning_effort": "low"}, "low"),
        ({"model_provider": "anthropic"}, None),
        ({"use_model": "deepseek-flash", "model_role": "advanced"}, "low"),
        ({"use_model": "deepseek-flash", "model_role": "decision"}, None),
    ],
)
async def test_assistant_agent_passes_reasoning_effort_for_the_selected_role(monkeypatch, kwargs, expected):
    class DummyAgent:
        async def ainvoke(self, _payload):
            return {"messages": [AIMessage(content="ok")]}

    captured = {}

    def fake_create_llm(**params):
        captured.update(params)
        return object()

    monkeypatch.setattr(assistant_mod, "create_agent", lambda **_kwargs: DummyAgent())
    monkeypatch.setattr(assistant_mod, "create_llm", fake_create_llm)
    env = assistant_mod.EnvConfig
    monkeypatch.setattr(env, "BASIC_MODEL", "deepseek-flash")
    monkeypatch.setattr(env, "ADVAN_MODEL", "deepseek-flash")
    monkeypatch.setattr(env, "BASIC_MODEL_PROVIDER", "deepseek_responses")
    monkeypatch.setattr(env, "ADVAN_MODEL_PROVIDER", "deepseek_responses")
    monkeypatch.setattr(env, "DECISION_MODEL_PROVIDER", "deepseek_responses")
    monkeypatch.setattr(env, "BASIC_REASONING_EFFORT", "medium")
    monkeypatch.setattr(env, "AGENT_CAPABILITY", "low")

    await assistant_mod.assistant_agent(user_prompt="hello", **kwargs)

    assert captured.get("reasoning_effort") == expected
    if expected is None:
        assert "reasoning_effort" not in captured


@pytest.mark.asyncio
@pytest.mark.parametrize("model_provider", ["openai", "deepseek"])
async def test_direct_basic_model_callers_use_the_same_reasoning_effort(monkeypatch, model_provider):
    from utils import reverse_geocode
    from utils.agents.subagents import document

    captured = []

    class DummyModel:
        async def ainvoke(self, _messages):
            return AIMessage(content="菲律宾海")

    def fake_create_llm(**params):
        captured.append(params)
        return DummyModel()

    monkeypatch.setattr(document, "create_llm", fake_create_llm)
    monkeypatch.setattr(reverse_geocode, "create_llm", fake_create_llm)
    for module in (document, reverse_geocode):
        monkeypatch.setattr(module.EnvConfig, "BASIC_MODEL", "deepseek-flash" if model_provider == "deepseek" else "gpt-4")
        monkeypatch.setattr(module.EnvConfig, "BASIC_MODEL_PROVIDER", model_provider)
        monkeypatch.setattr(module.EnvConfig, "BASIC_REASONING_EFFORT", "low")

    document.build_document_subagent()
    assert await reverse_geocode.reverse_geocode(15, 130) == "菲律宾海"

    assert [params["reasoning_effort"] for params in captured] == ["low", "low"]


@pytest.mark.asyncio
async def test_assistant_agent_uses_signal_model_config(monkeypatch):
    import types

    captured = {}

    class DummyAgent:
        async def ainvoke(self, payload):
            captured["payload"] = payload
            return {"messages": [types.SimpleNamespace(type="ai", content="ok", text="ok")]}

    monkeypatch.setattr(assistant_mod, "create_agent", lambda **_kwargs: DummyAgent())

    def capturing_create_llm(model, **kwargs):
        captured.update(kwargs)
        captured["model"] = model
        return object()

    monkeypatch.setattr(assistant_mod, "create_llm", capturing_create_llm)
    monkeypatch.setattr(assistant_mod.EnvConfig, "SIGNAL_MODEL", "signal-model")
    monkeypatch.setattr(assistant_mod.EnvConfig, "SIGNAL_MODEL_PROVIDER", "deepseek_signal")

    await assistant_mod.assistant_agent(user_prompt="hello", use_model="signal-model")

    assert captured["model"] == "signal-model"
    assert captured["provider"] == "deepseek_signal"
    assert "endpoint" not in captured


@pytest.mark.asyncio
async def test_assistant_agent_uses_daily_news_model_role(monkeypatch):
    import types

    captured = {}

    class DummyAgent:
        async def ainvoke(self, _payload):
            return {"messages": [types.SimpleNamespace(type="ai", content="ok", text="ok")]}

    monkeypatch.setattr(assistant_mod, "create_agent", lambda **_kwargs: DummyAgent())

    def capturing_create_llm(model, **kwargs):
        captured.update(kwargs)
        captured["model"] = model
        return object()

    monkeypatch.setattr(assistant_mod, "create_llm", capturing_create_llm)
    monkeypatch.setattr(assistant_mod.EnvConfig, "DAILY_NEWS_MODEL", "deepseek-v4-flash")
    monkeypatch.setattr(assistant_mod.EnvConfig, "DAILY_NEWS_MODEL_PROVIDER", "deepseek_responses")

    await assistant_mod.assistant_agent(
        user_prompt="生成早报",
        use_model="deepseek-v4-flash",
        model_role="daily_news",
    )

    assert captured["model"] == "deepseek-v4-flash"
    assert captured["provider"] == "deepseek_responses"


@pytest.mark.asyncio
async def test_assistant_agent_parses_structured_response_from_ai_json_text(monkeypatch):
    from pydantic import BaseModel

    class StructuredPayload(BaseModel):
        title: str
        count: int

    class DummyAgent:
        async def ainvoke(self, _payload):
            return {"messages": [types.SimpleNamespace(type="ai", text='{"title": "日报", "count": 2}', content="")]}

    monkeypatch.setattr(assistant_mod, "create_agent", lambda **_kwargs: DummyAgent())
    monkeypatch.setattr(assistant_mod, "create_llm", lambda **_kwargs: object())

    result = await assistant_mod.assistant_agent(
        system_prompt="system",
        user_prompt="hello",
        use_model="any-model",
        response_format=StructuredPayload,
    )

    assert result == StructuredPayload(title="日报", count=2)


@pytest.mark.asyncio
@pytest.mark.parametrize(("configured", "override", "expected"), [("", None, None), ("high", None, "high"), ("high", "low", "low")])
async def test_chat_agent_sends_only_explicit_effort_when_chat_completions(monkeypatch, configured, override, expected):
    import types

    from utils import llm_factory

    class DummyAgent:
        async def astream_events(self, payload, config=None, context=None, version=None):
            captured["payload"] = payload
            captured["config"] = config
            captured["context"] = context
            return _FakeStream(
                {"messages": [types.SimpleNamespace(type="ai", content="ok", text="ok", artifact=None)]},
            )

    def fake_create_deep_agent(**_kwargs):
        return DummyAgent()

    monkeypatch.setattr(cognitive_mod, "create_deep_agent", fake_create_deep_agent)

    captured = {}

    def capturing_create_llm(**kwargs):
        captured.update(kwargs)

        class DummyModel:
            pass

        return DummyModel()

    monkeypatch.setattr(cognitive_mod, "create_llm", capturing_create_llm)
    monkeypatch.setattr(cognitive_mod.EnvConfig, "ADVAN_MODEL_PROVIDER", "openrouter")
    monkeypatch.setattr(cognitive_mod.EnvConfig, "ADVANCED_REASONING_EFFORT", configured)
    monkeypatch.setattr(cognitive_mod.EnvConfig, "AGENT_CAPABILITY", "medium")
    monkeypatch.setitem(llm_factory.EnvConfig.LLM_PROVIDERS, "openrouter", {
        "type": "openai", "api_mode": "chat_completions", "base_url": "https://proxy.example.test/v1",
    })
    monkeypatch.setattr(cognitive_mod, "provider_request_overrides", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(
        cognitive_mod, "native_web_search_support", lambda *_args, **_kwargs: (False, "test route")
    )
    monkeypatch.setattr(
        cognitive_mod, "filter_messages_for_model_capabilities", inputs_mod.filter_messages_for_model_capabilities
    )
    monkeypatch.setattr(inputs_mod, "model_supports", lambda *_args, **_kwargs: False)

    frontier = cognitive_mod.FrontierCognitive.__new__(cognitive_mod.FrontierCognitive)
    frontier.tools = []
    cast(Any, frontier).backend = None

    await frontier.chat_agent(
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "hi"},
                    {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,abc"}},
                ],
            }
        ],
        user_id="u1",
        user_name="test",
        capability=override,
        group_id=123,
        audio_inputs=[b"audio"],
    )

    assert "use_responses_api" not in captured
    assert captured.get("provider") == "openrouter"
    assert "endpoint" not in captured
    assert captured.get("reasoning_effort") == expected
    if expected is None:
        assert "reasoning_effort" not in captured
    assert "verbosity" not in captured
    assert "model_kwargs" not in captured
    assert captured["payload"]["messages"][0]["content"] == (
        "hi\n\n[图片已省略：当前模型不支持视觉输入]"
    )
    assert captured["payload"]["audio_inputs"] == [b"audio"]
    assert str(captured["config"]["configurable"]["thread_id"]) == str(runtime_mod.agent_thread_id("u1", 123))


@pytest.mark.asyncio
@pytest.mark.parametrize("platform,expected_skills", [
    (None, []),
    ("qq", []),
    ("feishu", []),
])
async def test_chat_agent_uses_group_id_scoped_workspace(monkeypatch, tmp_path, platform, expected_skills):
    import types

    captured = {}

    class DummyAgent:
        async def astream_events(self, input=None, config=None, context=None, version=None):
            captured["payload"] = input
            captured["config"] = config
            captured["context"] = context
            return _FakeStream(
                {"messages": [types.SimpleNamespace(type="ai", content="ok", text="ok", artifact=None)]},
            )

    def fake_create_deep_agent(**kwargs):
        captured.update(kwargs)
        return DummyAgent()

    monkeypatch.setattr(cognitive_mod, "create_deep_agent", fake_create_deep_agent)
    monkeypatch.setattr(cognitive_mod, "create_llm", lambda **_kwargs: object())
    monkeypatch.setattr(
        cognitive_mod, "filter_messages_for_model_capabilities", lambda messages, *_args, **_kwargs: messages
    )

    frontier = cognitive_mod.FrontierCognitive.__new__(cognitive_mod.FrontierCognitive)
    frontier.tools = []
    frontier.document_subagent = cast(
        Any, {"name": "document-agent", "description": "document", "tools": []}
    )
    cast(Any, frontier).working_dir = str(tmp_path / "sandbox")
    conversation = (
        cognitive_mod.ConversationRef(platform=platform, account_id="bot", kind="group", conversation_id="123")
        if platform is not None else None
    )

    await frontier.chat_agent(
        messages=[{"role": "user", "content": "hi"}],
        user_id="u1",
        user_name="test",
        group_id=123,
        group_member_role="owner",
        conversation=conversation,
    )

    backend = captured["backend"]

    from deepagents.backends import CompositeBackend

    assert isinstance(backend, CompositeBackend)
    assert backend.default.virtual_mode is True
    assert backend.default.root_dir == str(tmp_path / "sandbox" / "workspaces" / "group-123")
    expected_routes = {"/skills/", "/memory/group-123/"}
    if platform == "qq":
        expected_routes.add("/.qq-turn/")
        expected_routes.add("/.qq-turn/blobs/")
        assert backend.artifacts_root == "/.qq-turn"
    assert set(backend.routes) == expected_routes
    assert backend.routes["/skills/"].root_dir == str(workspace_mod.PROJECT_ROOT / "skills")
    assert backend.routes["/memory/group-123/"].root_dir == str(
        tmp_path / "sandbox" / "memory" / "group-123"
    )
    assert captured["skills"] == ["/skills"]
    assert captured["payload"].get("pinned_skills", []) == expected_skills
    assert ("frontier.message_context.v1" in captured["system_prompt"]) is (platform in (None, "qq"))
    assert captured["memory"] == ["/memory/group-123/SOUL.md"]
    assert "/memory/group-123/SOUL.md" not in captured["system_prompt"]
    memory_middleware = next(
        item
        for item in captured["middleware"]
        if isinstance(item, legacy_graph.MemoryMiddleware)
    )
    assert memory_middleware.backend is backend
    assert memory_middleware.sources == ["/memory/group-123/SOUL.md"]
    assert memory_middleware.add_cache_control is True
    assert "<workspace_soul>" in memory_middleware.system_prompt
    assert "/memory/group-123/SOUL.md" in memory_middleware.system_prompt
    assert "稳定、跨会话仍有价值" in memory_middleware.system_prompt
    assert captured["subagents"] == [
        frontier.document_subagent,
    ]
    assert captured["state_schema"] is legacy_graph.GraphState
    assert captured["context_schema"] is cognitive_mod.FrontierRuntimeContext
    assert captured["permissions"][0].mode == "deny"
    assert captured["permissions"][0].operations == ["write"]
    assert (tmp_path / "sandbox" / "workspaces" / "group-123").is_dir()
    assert (tmp_path / "sandbox" / "memory").is_dir()
    assert captured["config"]["configurable"]["workspace_dir"] == str(
        tmp_path / "sandbox" / "workspaces" / "group-123"
    )
    assert captured["config"]["configurable"]["group_member_role"] == "owner"
    assert captured["context"] == cognitive_mod.FrontierRuntimeContext(
        user_id="u1",
        group_id=123,
        group_member_role="owner",
        workspace_dir=str(tmp_path / "sandbox" / "workspaces" / "group-123"),
        conversation=conversation,
    )


@pytest.mark.asyncio
async def test_chat_agent_without_local_tools_skips_platform_tools_and_delegation(
    monkeypatch, tmp_path
):
    captured = {}

    class DummyAgent:
        async def astream_events(self, input=None, config=None, context=None, version=None):
            captured["payload"] = input
            return _FakeStream(
                {"messages": [types.SimpleNamespace(type="ai", content="ok", text="ok")]},
            )

    monkeypatch.setattr(
        cognitive_mod,
        "create_deep_agent",
        lambda **kwargs: (captured.update(kwargs) or DummyAgent()),
    )
    monkeypatch.setattr(cognitive_mod, "create_llm", lambda **_kwargs: object())
    monkeypatch.setattr(
        cognitive_mod,
        "filter_messages_for_model_capabilities",
        lambda messages, *_args, **_kwargs: messages,
    )
    monkeypatch.setattr(cognitive_mod, "native_web_search_support", lambda *_args: (False, "test route"))
    monkeypatch.setattr(prompts_mod.EnvConfig, "SYSTEM_PROMPT", "QQ-only persona for {name}.")

    async def unexpected_capture_check(_text):
        raise AssertionError("A job without local tools must not run the browser-capture gate")

    monkeypatch.setattr(cognitive_mod, "detect_browser_capture_intent", unexpected_capture_check)

    frontier = cognitive_mod.FrontierCognitive.__new__(cognitive_mod.FrontierCognitive)
    frontier.tools = [types.SimpleNamespace(name="send_group_message")]
    frontier.document_subagent = cast(Any, {"name": "document-agent", "tools": []})
    cast(Any, frontier).working_dir = str(tmp_path / "sandbox")

    await frontier.chat_agent(
        messages=[{"role": "user", "content": "hi"}],
        user_id="news-job",
        user_name="Daily news",
        allow_local_tools=False,
        job_prompt="daily-news",
    )

    assert captured["tools"] == []
    assert "pinned_skills" not in captured["payload"]
    assert captured["subagents"] == []
    prompt = captured["system_prompt"]
    assert "日报归档或预览" in prompt
    assert "QQ-only persona" not in prompt
    assert "frontier.message_context.v1" not in prompt
    assert "get_recent_conversation" not in prompt
    assert "这是 QQ 私聊" not in prompt
    assert prompt.count("不要在输出中使用 Markdown 链接。") == 1


def test_build_agent_backend_creates_empty_soul_memory(tmp_path):
    working_dir = tmp_path / "sandbox"
    memory_dir = working_dir / "memory" / "123"

    backend = workspace_mod.build_agent_backend(str(working_dir), "123")

    soul_md = memory_dir / "SOUL.md"
    assert soul_md.is_file()
    assert soul_md.read_bytes() == b""
    assert not (memory_dir / "AGENTS.md").exists()
    assert cast(Any, backend.routes["/memory/123/"]).root_dir == str(memory_dir)


def test_build_agent_backend_recovers_non_utf8_soul_memory(tmp_path):
    working_dir = tmp_path / "sandbox"
    memory_dir = working_dir / "memory" / "123"
    memory_dir.mkdir(parents=True)
    soul_md = memory_dir / "SOUL.md"
    corrupt_content = b"# Agent memory\n" + b"\x80binary"
    soul_md.write_bytes(corrupt_content)

    backend = workspace_mod.build_agent_backend(str(working_dir), "123")

    assert soul_md.read_bytes() == b""
    backups = list(memory_dir.glob("SOUL.md.corrupt-*"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == corrupt_content
    assert cast(Any, backend.routes["/memory/123/"]).root_dir == str(memory_dir)


def test_build_agent_backend_preserves_valid_utf8_soul_memory(tmp_path):
    working_dir = tmp_path / "sandbox"
    memory_dir = working_dir / "memory" / "123"
    memory_dir.mkdir(parents=True)
    soul_md = memory_dir / "SOUL.md"
    custom_content = "# 群聊 SOUL\n保留这段人设。"
    soul_md.write_text(custom_content, encoding="utf-8")

    workspace_mod.build_agent_backend(str(working_dir), "123")

    assert soul_md.read_text(encoding="utf-8") == custom_content
    assert list(memory_dir.glob("SOUL.md.corrupt-*")) == []


@pytest.mark.asyncio
async def test_chat_agent_uses_user_id_scoped_workspace_for_dm(monkeypatch, tmp_path):
    import types

    captured = {}

    class DummyAgent:
        async def astream_events(self, payload, config=None, context=None, version=None):
            captured["payload"] = payload
            captured["config"] = config
            captured["context"] = context
            return _FakeStream(
                {"messages": [types.SimpleNamespace(type="ai", content="ok", text="ok", artifact=None)]},
            )

    def fake_create_deep_agent(**kwargs):
        captured.update(kwargs)
        return DummyAgent()

    monkeypatch.setattr(cognitive_mod, "create_deep_agent", fake_create_deep_agent)
    monkeypatch.setattr(cognitive_mod, "create_llm", lambda **_kwargs: object())
    monkeypatch.setattr(
        cognitive_mod, "filter_messages_for_model_capabilities", lambda messages, *_args, **_kwargs: messages
    )

    frontier = cognitive_mod.FrontierCognitive.__new__(cognitive_mod.FrontierCognitive)
    frontier.tools = []
    cast(Any, frontier).working_dir = str(tmp_path / "sandbox")

    await frontier.chat_agent(
        messages=[{"role": "user", "content": "hi"}],
        user_id="u1",
        user_name="test",
        group_id=None,
    )

    workspace_key = runtime_mod.conversation_workspace_key("u1", None)
    assert captured["backend"].default.root_dir == str(
        tmp_path / "sandbox" / "workspaces" / workspace_key
    )
    assert captured["config"]["configurable"]["workspace_dir"] == str(
        tmp_path / "sandbox" / "workspaces" / workspace_key
    )
    assert (tmp_path / "sandbox" / "workspaces" / workspace_key).is_dir()
    assert (tmp_path / "sandbox" / "memory" / workspace_key / "SOUL.md").read_bytes() == b""


@pytest.mark.asyncio
async def test_chat_agent_passes_base_system_prompt_from_load_method(monkeypatch, tmp_path):
    """load_system_prompt 返回的 system prompt 直接透传给 create_deep_agent，不做额外拼接。"""
    import types

    captured = {}

    class DummyAgent:
        async def astream_events(self, payload, config=None, context=None, version=None):
            return _FakeStream(
                {"messages": [types.SimpleNamespace(type="ai", content="ok", text="ok", artifact=None)]},
            )

    def fake_create_deep_agent(**kwargs):
        captured.update(kwargs)
        return DummyAgent()

    monkeypatch.setattr(cognitive_mod, "create_deep_agent", fake_create_deep_agent)
    monkeypatch.setattr(cognitive_mod, "create_llm", lambda **_kwargs: object())
    monkeypatch.setattr(
        cognitive_mod, "filter_messages_for_model_capabilities", lambda messages, *_args, **_kwargs: messages
    )
    monkeypatch.setattr(
        cognitive_mod.FrontierCognitive, "load_system_prompt", staticmethod(lambda *_args, **_kwargs: "base prompt")
    )
    monkeypatch.setattr(cognitive_mod, "native_web_search_support", lambda *_args: (False, "test route"))

    frontier = cognitive_mod.FrontierCognitive.__new__(cognitive_mod.FrontierCognitive)
    frontier.tools = []
    cast(Any, frontier).working_dir = str(tmp_path / "sandbox")

    await frontier.chat_agent(
        messages=[{"role": "user", "content": "hi"}],
        user_id="u1",
        user_name="test",
    )

    assert captured["system_prompt"] == "base prompt"


def test_agent_thread_id_isolated_by_group_and_user():
    group_user = runtime_mod.agent_thread_id("u1", 123)
    same_user_other_group = runtime_mod.agent_thread_id("u1", 456)
    other_user_same_group = runtime_mod.agent_thread_id("u2", 123)
    dm_user = runtime_mod.agent_thread_id("u1", None)

    assert group_user != same_user_other_group
    assert group_user != other_user_same_group
    assert group_user != dm_user


def test_conversation_workspace_key_isolated_by_scope():
    assert runtime_mod.conversation_workspace_key("123", None) == "dm-123"
    assert runtime_mod.conversation_workspace_key("user", 123) == "group-123"
    assert runtime_mod.conversation_workspace_key("123", None) != runtime_mod.conversation_workspace_key(
        "user",
        123,
    )
    unsafe = runtime_mod.conversation_workspace_key("../../other-user", None)
    assert unsafe.startswith("dm-h-")
    assert "other-user" not in unsafe
    assert "/" not in unsafe
    assert unsafe == runtime_mod.conversation_workspace_key("../../other-user", None)


@pytest.mark.asyncio
@pytest.mark.parametrize(("override", "expected"), [(None, "high"), ("medium", "medium")])
async def test_chat_agent_includes_reasoning_params_when_responses_api(monkeypatch, override, expected):
    import types

    class DummyAgent:
        async def astream_events(self, payload, config=None, context=None, version=None):
            return _FakeStream(
                {"messages": [types.SimpleNamespace(type="ai", content="ok", text="ok", artifact=None)]},
            )

    def fake_create_deep_agent(**_kwargs):
        return DummyAgent()

    monkeypatch.setattr(cognitive_mod, "create_deep_agent", fake_create_deep_agent)

    captured = {}

    def capturing_create_llm(**kwargs):
        captured.update(kwargs)

        class DummyModel:
            pass

        return DummyModel()

    monkeypatch.setattr(cognitive_mod, "create_llm", capturing_create_llm)
    monkeypatch.setattr(cognitive_mod, "provider_uses_responses_api", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(cognitive_mod.EnvConfig, "AGENT_CAPABILITY", "high")
    monkeypatch.setattr(
        cognitive_mod,
        "provider_request_overrides",
        lambda _model, _provider, *, user_id, cache_key: {"model_kwargs": {"prompt_cache_key": cache_key}},
    )

    frontier = cognitive_mod.FrontierCognitive.__new__(cognitive_mod.FrontierCognitive)
    frontier.tools = []
    cast(Any, frontier).backend = None

    await frontier.chat_agent(
        messages=[{"role": "user", "content": "hi"}],
        user_id="u1",
        user_name="test",
        capability=override,
    )

    assert "use_responses_api" not in captured
    assert captured.get("reasoning_effort") == expected
    assert captured.get("verbosity") == "low"
    cache_key = captured["model_kwargs"]["prompt_cache_key"]
    assert cache_key == cognitive_mod._prompt_cache_key(
        model=cognitive_mod.EnvConfig.ADVAN_MODEL,
        workspace_key=runtime_mod.conversation_workspace_key("u1", None),
    )
    assert "u1" not in cache_key
    assert len(cache_key) <= 64


def test_prompt_cache_key_is_stable_and_scoped_without_plaintext_identity():
    first = cognitive_mod._prompt_cache_key(
        model="gpt-5.4",
        workspace_key="123456789",
    )

    assert first == cognitive_mod._prompt_cache_key(
        model="gpt-5.4",
        workspace_key="123456789",
    )
    assert first != cognitive_mod._prompt_cache_key(
        model="gpt-5.4",
        workspace_key="987654321",
    )
    assert first != cognitive_mod._prompt_cache_key(model="gpt-5.4-mini", workspace_key="123456789")
    assert "123456789" not in first


_OFFICIAL_DEEPSEEK_PROFILES = {
    "responses": {"type": "openai", "api_mode": "responses", "base_url": "https://api.deepseek.com"},
    "chat_completions": {"type": "deepseek", "api_mode": "chat_completions", "base_url": ""},
    "messages": {"type": "anthropic", "api_mode": "messages", "base_url": "https://api.deepseek.com/anthropic"},
}


@pytest.mark.parametrize(
    "api_mode",
    ["responses", "chat_completions", "messages"],
)
def test_provider_request_overrides_isolates_official_deepseek_routes(
    monkeypatch,
    api_mode,
):
    monkeypatch.setattr(
        cognitive_mod.EnvConfig,
        "LLM_PROVIDERS",
        {"deepseek_route": _OFFICIAL_DEEPSEEK_PROFILES[api_mode]},
    )
    workspace_key = "group-123456789"
    pseudonym = cognitive_mod._provider_user_id(
        workspace_key=workspace_key,
    )

    overrides = cognitive_mod._provider_request_overrides(
        model="deepseek-v4-pro",
        provider="deepseek_route",
        workspace_key=workspace_key,
    )

    expected = {
        "responses": {"model_kwargs": {"user": pseudonym}},
        "chat_completions": {"extra_body": {"user_id": pseudonym}},
        "messages": {"model_kwargs": {"metadata": {"user_id": pseudonym}}},
    }
    assert overrides == expected[api_mode]
    assert re.fullmatch(r"[A-Za-z0-9_-]+", pseudonym)
    assert "123456789" not in pseudonym
    assert len(pseudonym) <= 64


def test_provider_user_id_is_stable_and_scoped_to_the_workspace():
    private = cognitive_mod._provider_user_id(
        workspace_key="dm-123",
    )

    assert private == cognitive_mod._provider_user_id(
        workspace_key="dm-123",
    )
    assert private != cognitive_mod._provider_user_id(
        workspace_key="group-123",
    )


def test_provider_request_overrides_keeps_anthropic_cache_control_off_proxies(monkeypatch):
    monkeypatch.setattr(
        cognitive_mod.EnvConfig,
        "LLM_PROVIDERS",
        {
            "proxy": {"type": "anthropic", "api_mode": "messages", "base_url": "https://proxy.example.com"},
            "anthropic": {"type": "anthropic", "api_mode": "messages", "base_url": ""},
        },
    )

    assert cognitive_mod._provider_request_overrides(
        model="claude-sonnet-4",
        provider="proxy",
        workspace_key="dm-u1",
    ) == {}

    assert cognitive_mod._provider_request_overrides(
        model="claude-sonnet-4",
        provider="anthropic",
        workspace_key="dm-u1",
    ) == {"model_kwargs": {"cache_control": {"type": "ephemeral"}}}


@pytest.mark.parametrize(
    ("api_mode", "expected_key"),
    [("responses", "extra_body"), ("chat_completions", "extra_body"), ("messages", "model_kwargs")],
)
def test_provider_request_overrides_adds_deepseek_chatbot_features(
    monkeypatch,
    api_mode,
    expected_key,
):
    monkeypatch.setattr(
        cognitive_mod.EnvConfig,
        "LLM_PROVIDERS",
        {
            "deepseek_route": {
                **_OFFICIAL_DEEPSEEK_PROFILES[api_mode],
                "safety_check": {"level": "high"},
                "title": {"enabled": True},
            }
        },
    )

    overrides = cognitive_mod._provider_request_overrides(
        model="deepseek-flash",
        provider="deepseek_route",
        workspace_key="group-1",
    )

    payload = overrides[expected_key]
    assert payload["safety_check"] == {"level": "high"}
    assert payload["title"] == {"enabled": True}
    assert set(payload) >= {"safety_check", "title"}
    if api_mode == "responses":
        assert overrides["model_kwargs"]["user"] == cognitive_mod._provider_user_id(
            workspace_key="group-1",
        )


@pytest.mark.asyncio
async def test_chat_agent_stabilizes_tool_order_and_keeps_gated_tools_at_tail(monkeypatch, tmp_path):
    captured: dict[str, Any] = {}

    class DummyAgent:
        async def astream_events(self, payload, config=None, context=None, version=None):
            return _FakeStream(
                {"messages": [types.SimpleNamespace(type="ai", content="ok", text="ok")]},
            )

    def tool(name):
        return types.SimpleNamespace(name=name)

    async def capture_intent(_text):
        return {"webpage_screenshot", "webpage_recording"}

    monkeypatch.setattr(
        cognitive_mod,
        "agent_tools",
        types.SimpleNamespace(
            restricted_tools=[
                tool("webpage_screenshot"),
                tool("webpage_recording"),
            ],
            skill_tools=[tool("ens_normal"), tool("get_china_earthquake")],
        ),
    )
    monkeypatch.setattr(
        cognitive_mod,
        "create_deep_agent",
        lambda **kwargs: (captured.update(kwargs) or DummyAgent()),
    )
    monkeypatch.setattr(cognitive_mod, "create_llm", lambda **_kwargs: object())
    monkeypatch.setattr(cognitive_mod, "provider_uses_responses_api", lambda *_args: False)
    monkeypatch.setattr(cognitive_mod, "provider_request_overrides", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(cognitive_mod, "native_web_search_support", lambda *_args: (False, "test route"))
    monkeypatch.setattr(
        cognitive_mod,
        "filter_messages_for_model_capabilities",
        lambda messages, *_args, **_kwargs: messages,
    )
    monkeypatch.setattr(
        cognitive_mod,
        "detect_browser_capture_intent",
        capture_intent,
    )
    monkeypatch.setattr(cognitive_mod.EnvConfig, "ADVAN_MODEL", "custom-model")

    frontier = cognitive_mod.FrontierCognitive.__new__(cognitive_mod.FrontierCognitive)
    frontier.tools = [tool("zeta"), tool("alpha"), tool("query-z"), tool("query-a")]
    frontier.document_subagent = cast(Any, {"name": "document-agent", "tools": []})
    cast(Any, frontier).working_dir = str(tmp_path / "sandbox")

    await frontier.chat_agent(
        messages=[{"role": "user", "content": "capture this page"}],
        user_id="u1",
        user_name="test",
        user_text="capture this page",
    )

    tool_names = [item.name for item in captured["tools"]]
    assert tool_names == [
        "alpha",
        "query-a",
        "query-z",
        "zeta",
        "webpage_recording",
        "webpage_screenshot",
    ]
    skill_middleware = next(
        middleware for middleware in captured["middleware"] if isinstance(middleware, legacy_graph.TurnSkillsMiddleware)
    )
    assert [tool.name for tool in skill_middleware.tools] == ["ens_normal", "get_china_earthquake"]
    assert captured["subagents"] == [frontier.document_subagent]
    assert "委派 document-agent" in captured["system_prompt"]
    assert "ignore_case=true" in captured["system_prompt"]


@pytest.mark.asyncio
@pytest.mark.parametrize("reload_during_gate", [False, True])
async def test_chat_agent_uses_consistent_model_config_and_timeout(monkeypatch, reload_during_gate):

    class DummyAgent:
        async def astream_events(self, payload, config=None, context=None, version=None):
            return _FakeStream(
                {"messages": [types.SimpleNamespace(type="ai", content="ok", text="ok", artifact=None)]},
            )

    def fake_create_deep_agent(**_kwargs):
        return DummyAgent()

    monkeypatch.setattr(cognitive_mod, "create_deep_agent", fake_create_deep_agent)

    captured = {}

    async def capture_intent(_text):
        await asyncio.sleep(0)
        if reload_during_gate:
            monkeypatch.setattr(cognitive_mod.EnvConfig, "ADVAN_MODEL", "updated-model")
        return set()

    def filter_messages(messages, model, **_kwargs):
        captured["input_model"] = model
        return messages

    def capturing_create_llm(**kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(cognitive_mod, "create_llm", capturing_create_llm)
    monkeypatch.setattr(cognitive_mod, "filter_messages_for_model_capabilities", filter_messages)
    monkeypatch.setattr(cognitive_mod, "detect_browser_capture_intent", capture_intent)
    monkeypatch.setattr(cognitive_mod.EnvConfig, "ADVAN_MODEL", "initial-model")
    monkeypatch.setattr(cognitive_mod.EnvConfig, "AGENT_LLM_TIMEOUT_SECONDS", 1234, raising=False)

    frontier = cognitive_mod.FrontierCognitive.__new__(cognitive_mod.FrontierCognitive)
    frontier.tools = []
    cast(Any, frontier).working_dir = os.getcwd()

    await frontier.chat_agent(
        messages=[{"role": "user", "content": "hi"}],
        user_id="u1",
        user_name="test",
    )

    assert captured["timeout"] == 1234
    assert captured["model"] == captured["input_model"]
    assert captured["model"] == ("updated-model" if reload_during_gate else "initial-model")


async def _run_chat_agent_with_web_search(
    monkeypatch,
    tmp_path,
    *,
    supported: bool,
    model: str | None = None,
    user_text: str | None = None,
    tools: list | None = None,
    **request_options,
) -> dict:
    """构造 chat_agent 运行环境并捕获 create_deep_agent 的 tools/system_prompt 参数。"""

    class DummyAgent:
        async def astream_events(self, payload, config=None, context=None, version=None):
            captured["payload"] = payload
            return _FakeStream(
                {"messages": [types.SimpleNamespace(type="ai", content="ok", text="ok", artifact=None)]},
            )

    captured = {}

    def fake_create_deep_agent(**kwargs):
        captured["tools"] = list(kwargs.get("tools") or [])
        captured["middleware"] = list(kwargs.get("middleware") or [])
        captured["system_prompt"] = kwargs.get("system_prompt", "")
        captured["memory"] = kwargs.get("memory")
        captured["skills"] = kwargs.get("skills")
        return DummyAgent()

    monkeypatch.setattr(cognitive_mod, "create_deep_agent", fake_create_deep_agent)
    monkeypatch.setattr(cognitive_mod, "create_llm", lambda **_kwargs: object())
    monkeypatch.setattr(
        cognitive_mod, "filter_messages_for_model_capabilities", lambda messages, *_args, **_kwargs: messages
    )
    monkeypatch.setattr(cognitive_mod, "provider_uses_responses_api", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(cognitive_mod, "native_web_search_support", lambda *_args: (supported, "test route"))
    if model is not None:
        monkeypatch.setattr(cognitive_mod.EnvConfig, "ADVAN_MODEL", model)

    frontier = cognitive_mod.FrontierCognitive.__new__(cognitive_mod.FrontierCognitive)
    frontier.tools = tools or []
    cast(Any, frontier).working_dir = str(tmp_path / "sandbox")

    await frontier.chat_agent(
        messages=[{"role": "user", "content": "hi"}],
        user_id="u1",
        user_name="test",
        group_id=123,
        user_text=user_text,
        **request_options,
    )
    return captured


@pytest.mark.asyncio
@pytest.mark.parametrize("research", [False, True])
async def test_daily_news_graph_uses_json_prompt_without_qq_persona_or_memory(monkeypatch, tmp_path, research):
    monkeypatch.setattr(prompts_mod.EnvConfig, "SYSTEM_PROMPT", "QQ-only persona for {name}.")
    captured = await _run_chat_agent_with_web_search(
        monkeypatch, tmp_path, supported=True, job_prompt="daily-news", pinned_skills=("daily-news",),
        allow_local_tools=False, allow_native_web_search=research,
    )

    prompt = captured["system_prompt"]
    assert "最终只返回符合请求中 schema 的一个 JSON 对象" in prompt
    assert "直接返回聊天正文" not in prompt
    assert "QQ-only persona" not in prompt
    assert "send_plain_text" not in prompt
    assert prompt.count("不要在输出中使用 Markdown 链接。") == 1
    assert captured["skills"] == ["/skills/daily-news"]
    assert captured["payload"]["pinned_skills"] == ["daily-news"]
    assert captured["memory"] is None
    assert not any(isinstance(item, legacy_graph.MemoryMiddleware) for item in captured["middleware"])
    assert any(isinstance(item, NativeWebSearchMiddleware) for item in captured["middleware"]) is research


@pytest.mark.asyncio
async def test_scheduled_task_leaves_final_delivery_to_dispatcher(monkeypatch, tmp_path):
    tools = [types.SimpleNamespace(name=name) for name in ("send_plain_text", "send_group_message")]
    captured = await _run_chat_agent_with_web_search(
        monkeypatch, tmp_path, supported=False, tools=tools, job_prompt="scheduled-task",
    )

    assert "将最终正文与工件交给调度器投递" in captured["system_prompt"]
    assert "send_plain_text" not in captured["system_prompt"]
    assert "这是 QQ 群聊" not in captured["system_prompt"]
    assert [item.name for item in captured["tools"]] == ["send_group_message"]
    assert "pinned_skills" not in captured["payload"]


@pytest.mark.asyncio
async def test_chat_agent_injects_native_web_search_when_supported(monkeypatch, tmp_path):
    captured = await _run_chat_agent_with_web_search(monkeypatch, tmp_path, supported=True)

    assert {"type": "web_search"} not in captured["tools"]
    assert any(isinstance(item, NativeWebSearchMiddleware) for item in captured["middleware"])
    filesystem = next(item for item in captured["middleware"] if type(item).__name__ == "FilesystemMiddleware")
    assert filesystem.offload_binary_content is True
    assert WEB_SEARCH_PROMPT_HINT not in captured["system_prompt"]
    assert deepseek_web.DEEPSEEK_WEB_SEARCH_PROMPT_HINT not in captured["system_prompt"]


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_tools", [True, False])
async def test_chat_agent_mounts_hosted_tools_independently_of_web_search(monkeypatch, tmp_path, allow_tools):
    from utils.providers.legacy_web import OpenAIHostedToolsMiddleware

    monkeypatch.setattr(cognitive_mod.EnvConfig, "ADVAN_MODEL_PROVIDER", "official")
    monkeypatch.setattr(cognitive_mod.EnvConfig, "LLM_PROVIDERS", {"official": {
        "type": "openai", "api_mode": "responses", "base_url": "https://api.openai.com", "native_web_search": False,
    }})
    captured = await _run_chat_agent_with_web_search(
        monkeypatch, tmp_path, model="gpt-5.4", supported=False, allow_local_tools=allow_tools,
    )
    assert any(isinstance(item, OpenAIHostedToolsMiddleware) for item in captured["middleware"]) is allow_tools
    assert not any(isinstance(item, NativeWebSearchMiddleware) for item in captured["middleware"])


@pytest.mark.asyncio
async def test_chat_agent_skips_web_search_when_route_unsupported(monkeypatch, tmp_path):
    captured = await _run_chat_agent_with_web_search(monkeypatch, tmp_path, supported=False)

    assert {"type": "web_search"} not in captured["tools"]
    assert not any(isinstance(item, NativeWebSearchMiddleware) for item in captured["middleware"])
    assert WEB_SEARCH_PROMPT_HINT not in captured["system_prompt"]


@pytest.mark.asyncio
async def test_chat_agent_exposes_standalone_search_without_native_web_search(monkeypatch, tmp_path):
    tools = [types.SimpleNamespace(name=name) for name in ("deepseek_web_search", "deepseek_web_fetch")]
    captured = await _run_chat_agent_with_web_search(monkeypatch, tmp_path, supported=False, tools=tools)

    assert {tool.name for tool in tools} <= {tool.name for tool in captured["tools"]}
    assert SEARCH_PROMPT_HINT in captured["system_prompt"]


@pytest.mark.asyncio
async def test_chat_agent_advertises_deepseek_hosted_tools(monkeypatch, tmp_path):
    hosted = ("deepseek_web_search", "deepseek_read_url")
    monkeypatch.setattr(cognitive_mod.EnvConfig, "ADVAN_MODEL_PROVIDER", "deepseek_responses")
    captured = await _run_chat_agent_with_web_search(monkeypatch, tmp_path, supported=True, model="deepseek-flash")
    assert SEARCH_PROMPT_HINT not in captured["system_prompt"]
    middleware = next(item for item in captured["middleware"] if isinstance(item, DeepSeekWebSearchMiddleware))
    assert middleware.tool_types == hosted
    assert deepseek_web.DEEPSEEK_WEB_SEARCH_PROMPT_HINT not in captured["system_prompt"]
    assert WEB_SEARCH_PROMPT_HINT not in captured["system_prompt"]


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_local_tools", [False, True])
async def test_chat_agent_pins_ens_for_explicit_vep_only_when_tools_are_allowed(monkeypatch, tmp_path, allow_local_tools):
    monkeypatch.setattr(cognitive_mod, "agent_tools", types.SimpleNamespace(
        restricted_tools=[],
        skill_tools=[types.SimpleNamespace(name="ens_professional")],
    ))
    token = cognitive_mod._ens_prefix.set("vep")
    try:
        captured = await _run_chat_agent_with_web_search(
            monkeypatch, tmp_path, supported=False, allow_local_tools=allow_local_tools,
        )
    finally:
        cognitive_mod._ens_prefix.reset(token)

    assert ("ens-weather" in captured["payload"].get("pinned_skills", [])) is allow_local_tools
    assert "ens_professional" not in {item.name for item in captured["tools"]}
    assert any(isinstance(item, legacy_graph.TurnSkillsMiddleware) for item in captured["middleware"]) is allow_local_tools


@pytest.mark.asyncio
async def test_chat_agent_never_installs_answer_rubric(monkeypatch, tmp_path):
    """Regression guard: the answer-rubric middleware was removed from the graph.

    The ``answer_rubric_*`` settings are gone as well, so no run may install a
    rubric middleware, carry a ``rubric`` payload key, or expose the removed
    symbols, whether or not direct text is present.
    """

    with_text = await _run_chat_agent_with_web_search(
        monkeypatch,
        tmp_path,
        supported=False,
        user_text="请解释这个错误",
    )
    without_text = await _run_chat_agent_with_web_search(monkeypatch, tmp_path, supported=False)

    for captured in (with_text, without_text):
        assert not any(type(item).__name__ == "RubricMiddleware" for item in captured["middleware"])
        assert "rubric" not in captured["payload"]

    assert not hasattr(cognitive_mod, "ANSWER_RUBRIC")
    assert not hasattr(cognitive_mod.EnvConfig, "ANSWER_RUBRIC_ENABLED")
    assert not hasattr(cognitive_mod.EnvConfig, "ANSWER_RUBRIC_MAX_ITERATIONS")


def test_native_web_search_middleware_injects_provider_tool_at_model_boundary():
    request = types.SimpleNamespace(tools=[types.SimpleNamespace(name="local_tool")], system_message=None)

    def override(**changes):
        return types.SimpleNamespace(**{**request.__dict__, **changes})

    request.override = override
    captured = {}

    def handler(updated_request):
        captured["tools"] = updated_request.tools
        captured["system_message"] = updated_request.system_message
        return "ok"

    result = NativeWebSearchMiddleware().wrap_model_call(request, handler)

    assert result == "ok"
    assert captured["tools"][0].name == "local_tool"
    assert captured["tools"][1] == {"type": "web_search"}
    assert WEB_SEARCH_PROMPT_HINT in captured["system_message"].text


def test_native_web_search_middleware_injects_deepseek_chatbot_tools():
    request = types.SimpleNamespace(tools=[], system_message=None)

    def override(**changes):
        return types.SimpleNamespace(**{**request.__dict__, **changes})

    request.override = override
    captured = {}

    def handler(updated):
        captured["tools"] = updated.tools
        captured["system_message"] = updated.system_message
        return types.SimpleNamespace(result=[AIMessage("ok")])

    DeepSeekWebSearchMiddleware().wrap_model_call(request, handler)

    assert captured["tools"] == [
        {"type": "deepseek_web_search"},
        {"type": "deepseek_read_url"},
    ]
    assert deepseek_web.DEEPSEEK_WEB_SEARCH_PROMPT_HINT in captured["system_message"].text


def test_deepseek_search_fallback_preserves_prompt_and_propagates_second_failure():
    class Request(types.SimpleNamespace):
        def override(self, **changes):
            return Request(**(vars(self) | changes))

    local = types.SimpleNamespace(name="local_lookup")
    request = Request(tools=[local], system_message=SystemMessage("Original system prompt"))
    middleware = DeepSeekWebSearchMiddleware()
    attempts = []

    def handler(updated):
        attempts.append(updated)
        if len(attempts) == 1:
            raise model_errors.ModelInvalidRequestError("tools: deepseek_web_search rejected")
        raise model_errors.ModelAuthenticationError("fallback authentication failed")

    with pytest.raises(model_errors.ModelAuthenticationError, match="fallback authentication failed"):
        middleware.wrap_model_call(request, handler)

    assert len(attempts) == 2
    assert deepseek_web.DEEPSEEK_WEB_SEARCH_PROMPT_HINT in attempts[0].system_message.text
    assert attempts[1].tools == [local]
    assert attempts[1].system_message.text.startswith("Original system prompt")
    assert deepseek_web.DEEPSEEK_WEB_SEARCH_PROMPT_HINT not in attempts[1].system_message.text
    assert deepseek_web._DEEPSEEK_WEB_FALLBACK_HINT in attempts[1].system_message.text


@pytest.mark.parametrize("schema", ["frontier.qq_message.v1", "frontier.message_context.v1"])
def test_deepseek_search_followup_uses_same_sender_topic_without_changing_history(schema):
    def context(user_id, text):
        envelope = {"schema": schema, "sender": {"user_id": user_id}}
        if schema == "frontier.qq_message.v1":
            return HumanMessage(content=json.dumps({**envelope, "content": text}, ensure_ascii=False))
        return HumanMessage(content=f"{json.dumps(envelope, ensure_ascii=False)}\n{text}")

    topic = "恶魔叮的异色是什么颜色"
    current = HumanMessage(content="@555\n找一下")
    pinned = HumanMessage(content="排版说明", additional_kwargs={"lc_source": "pinned_skill"})
    previous = [context("123", f"@555\n{topic}"), context("789", "另一个人的话题")]

    class Request(types.SimpleNamespace):
        def override(self, **changes):
            return Request(**(vars(self) | changes))

    request = Request(tools=[], messages=[*previous, current, pinned], system_message=None)
    middleware = DeepSeekWebSearchMiddleware.for_turn(
        user_text=current.content, user_id="123", bot_user_id="555",
    )
    captured = []

    def handler(updated):
        captured.append(updated)
        return types.SimpleNamespace(result=[AIMessage("ok")])

    middleware.wrap_model_call(request, handler)
    (updated,) = captured

    assert updated.tools == [{"type": item} for item in middleware.tool_types]
    assert updated.messages[:-1] == [*previous, pinned]
    assert updated.messages[-1].content.startswith("@555\n找一下")
    assert topic in updated.messages[-1].content and "本轮可联网时" in updated.messages[-1].content
    assert "附来源" not in updated.messages[-1].content
    assert updated.messages[-1].content.count("@555") == 1
    assert "另一个人的话题" not in updated.messages[-1].content
    assert request.messages == [*previous, current, pinned] and current.content == "@555\n找一下"


@pytest.mark.parametrize(("message", "expected"), [("@555\n找一下！", "找一下"), ("@5551 找一下", "@5551 找一下")])
def test_lookup_text_strips_only_current_qq_bot_mention(message, expected):
    assert deepseek_web._lookup_text(message, "555") == expected


def test_skip_reply_updates_state_and_closes_model_loop():
    command = cognitive_mod.skip_reply(
        "not_addressed",
        runtime=types.SimpleNamespace(tool_call_id="call-1"),
    )

    assert command.update["suppress_reply"] is True
    assert command.update["messages"][0].tool_call_id == "call-1"
    middleware = legacy_graph.SilentReplyMiddleware()
    assert middleware.before_model({"suppress_reply": True}, None) == {"jump_to": "end"}
    assert middleware.before_model({"suppress_reply": False}, None) is None


@pytest.mark.asyncio
async def test_chat_agent_can_finish_without_a_reply(monkeypatch, tmp_path):
    captured = {}

    class DummyAgent:
        async def astream_events(self, payload, config=None, context=None, version=None):
            captured["payload"] = payload
            captured["config"] = config
            return _FakeStream(
                {
                    "messages": [types.SimpleNamespace(type="tool", artifact="must-not-send")],
                    "suppress_reply": True,
                },
            )

    def fake_create_deep_agent(**kwargs):
        captured.update(kwargs)
        return DummyAgent()

    async def no_capture_tools(_text):
        return set()

    monkeypatch.setattr(cognitive_mod, "create_deep_agent", fake_create_deep_agent)
    monkeypatch.setattr(cognitive_mod, "create_llm", lambda **_kwargs: object())
    monkeypatch.setattr(cognitive_mod, "detect_browser_capture_intent", no_capture_tools)
    monkeypatch.setattr(
        cognitive_mod,
        "filter_messages_for_model_capabilities",
        lambda messages, *_args, **_kwargs: messages,
    )
    monkeypatch.setattr(cognitive_mod, "native_web_search_support", lambda *_args: (False, "test route"))

    frontier = cognitive_mod.FrontierCognitive.__new__(cognitive_mod.FrontierCognitive)
    frontier.tools = []
    cast(Any, frontier).working_dir = str(tmp_path / "sandbox")

    result = await frontier.chat_agent(
        messages=[{"role": "user", "content": "群聊中的一句话"}],
        user_id="u1",
        user_name="test",
        group_id=123,
        allow_silent_reply=True,
    )

    assert cognitive_mod.skip_reply in captured["tools"]
    assert any(
        isinstance(item, legacy_graph.SilentReplyMiddleware)
        for item in captured["middleware"]
    )
    assert captured["payload"]["suppress_reply"] is False
    assert captured["config"]["configurable"]["virtual_roots"] == {
        "/memory/group-123/": str(tmp_path / "sandbox" / "memory" / "group-123"),
        "/": str(tmp_path / "sandbox" / "workspaces" / "group-123"),
    }
    assert result["should_reply"] is False
    assert result["uni_messages"] == []
    assert result["response"]["messages"][0].content == ""


@pytest.mark.asyncio
async def test_provider_tool_search_excludes_native_provider_tools(monkeypatch, tmp_path):
    captured_searchable_tools = []

    class DummyProviderToolSearchMiddleware:
        def __init__(self, *, searchable_tools):
            captured_searchable_tools.append(searchable_tools)

    monkeypatch.setattr(legacy_graph, "ProviderToolSearchMiddleware", DummyProviderToolSearchMiddleware)
    from utils import llm_factory

    monkeypatch.setattr(llm_factory.EnvConfig, "LLM_PROVIDERS", {"openai": {
        "type": "openai", "api_mode": "responses", "base_url": "https://api.openai.com/v1",
    }})
    await _run_chat_agent_with_web_search(
        monkeypatch,
        tmp_path,
        supported=True,
        model="gpt-5.4",
    )

    assert captured_searchable_tools == [[]]


class TestProgressEvent:
    """ProgressEvent 类型单元测试。"""

    def test_construct_minimal(self):
        from utils.agents.progress import ProgressEvent

        event = ProgressEvent(type="thinking", message="test")
        assert event.type == "thinking"
        assert event.message == "test"
        assert event.detail is None

    def test_construct_with_detail(self):
        from utils.agents.progress import ProgressEvent

        event = ProgressEvent(
            type="tool_call",
            message="test",
            detail={"tool_name": "search"},
        )
        assert event.detail == {"tool_name": "search"}

    def test_all_type_literals_valid(self):
        from utils.agents.progress import ProgressEvent

        valid_types: list[
            Literal[
                "thinking",
                "tool_call",
                "tool_result",
                "subagent_start",
                "subagent_done",
                "assistant_preamble",
                "text_delta",
                "done",
            ]
        ] = [
            "thinking",
            "tool_call",
            "tool_result",
            "subagent_start",
            "subagent_done",
            "assistant_preamble",
            "text_delta",
            "done",
        ]
        for t in valid_types:
            event = ProgressEvent(type=t, message="test")
            assert event.type == t


class TestEmitProgress:
    """emit_progress 安全调用测试。"""

    @pytest.mark.asyncio
    async def test_does_nothing_when_reporter_is_none(self):
        from utils.agents.progress import ProgressEvent, emit_progress

        event = ProgressEvent(type="thinking", message="test")
        await emit_progress(None, event)

    @pytest.mark.asyncio
    async def test_calls_reporter_with_event(self):
        from utils.agents.progress import ProgressEvent, emit_progress

        received: list[ProgressEvent] = []

        async def reporter(e: ProgressEvent) -> None:
            received.append(e)

        event = ProgressEvent(type="thinking", message="hello")
        await emit_progress(reporter, event)
        assert len(received) == 1
        assert received[0] is event

    @pytest.mark.asyncio
    async def test_reporter_exception_does_not_propagate(self):
        from utils.agents.progress import ProgressEvent, emit_progress

        async def failing_reporter(_e: ProgressEvent) -> None:
            raise RuntimeError("boom")

        event = ProgressEvent(type="thinking", message="test")
        await emit_progress(failing_reporter, event)


class TestCollectProgress:
    """collect_progress 消费 astream_events v3 projection 的测试。"""

    @staticmethod
    def _mock_stream(*, subagents=(), tool_calls=(), messages=()):
        """构造一个与 astream_events v3 接口兼容的 mock stream。"""

        class MockStream:
            def __init__(self):
                self.subagents = _AsyncIter(subagents)
                self.tool_calls = _AsyncIter(tool_calls)
                self.messages = _AsyncIter(messages)

        return MockStream()

    @pytest.mark.asyncio
    async def test_noop_when_reporter_is_none(self):
        from utils.agents.progress import collect_progress

        stream = self._mock_stream()
        await collect_progress(stream, None)

    @pytest.mark.asyncio
    async def test_emits_thinking_on_first_message(self):
        from unittest.mock import MagicMock

        from utils.agents.progress import collect_progress

        mock_text = MagicMock()
        mock_text.__aiter__.return_value = iter([])

        mock_msg = MagicMock()
        mock_msg.text = mock_text

        stream = self._mock_stream(messages=[mock_msg])
        reporter = MagicMock()

        await collect_progress(stream, reporter)

        thinking_calls = [c for c in reporter.call_args_list if c[0][0].type == "thinking"]
        assert len(thinking_calls) == 1

    @pytest.mark.asyncio
    async def test_emits_tool_call_start_from_live_message_projection(self):
        """工具调用参数流应在工具真正执行前触发早期事件。"""
        from unittest.mock import AsyncMock, MagicMock

        from utils.agents.progress import collect_progress

        mock_text = MagicMock()
        mock_text.__aiter__.return_value = _AsyncIter([])
        mock_msg = MagicMock()
        mock_msg.text = mock_text
        mock_msg.tool_calls = _AsyncIter([{"name": "web_search", "args": ""}])
        mock_msg.tool_calls.__await__ = lambda: asyncio.sleep(0).__await__()
        reporter = AsyncMock()

        await collect_progress(self._mock_stream(messages=[mock_msg]), reporter)

        early = [call.args[0] for call in reporter.call_args_list if call.args[0].type == "tool_call_start"]
        assert len(early) == 1
        assert early[0].detail == {"tool_name": "web_search", "early": True}

    @pytest.mark.asyncio
    async def test_emits_subagent_start(self):
        from unittest.mock import MagicMock

        from utils.agents.progress import collect_progress

        mock_sub = MagicMock()
        mock_sub.name = "document-agent"

        stream = self._mock_stream(subagents=[mock_sub])
        reporter = MagicMock()

        await collect_progress(stream, reporter)

        subagent_calls = [c for c in reporter.call_args_list if c[0][0].type == "subagent_start"]
        assert len(subagent_calls) == 1
        assert subagent_calls[0][0][0].detail["name"] == "document-agent"

    @pytest.mark.asyncio
    async def test_emits_subagent_done_for_terminal_status(self):
        from unittest.mock import AsyncMock

        from utils.agents.progress import collect_progress

        subagent = types.SimpleNamespace(name="document-agent", status="completed")
        reporter = AsyncMock()

        await collect_progress(self._mock_stream(subagents=[subagent]), reporter)

        events = [call.args[0] for call in reporter.call_args_list]
        assert [(event.type, event.detail["status"]) for event in events] == [("subagent_done", "completed")]

    @pytest.mark.asyncio
    async def test_emits_tool_call(self):
        from unittest.mock import MagicMock

        from utils.agents.progress import collect_progress

        mock_tc = MagicMock()
        mock_tc.tool_name = "web_search"

        stream = self._mock_stream(tool_calls=[mock_tc])
        reporter = MagicMock()

        await collect_progress(stream, reporter)

        tool_calls = [c for c in reporter.call_args_list if c[0][0].type == "tool_call"]
        assert len(tool_calls) == 1
        assert tool_calls[0][0][0].detail["tool_name"] == "web_search"

    @pytest.mark.asyncio
    async def test_emits_tool_result_when_completed(self):
        from unittest.mock import AsyncMock

        from utils.agents.progress import collect_progress

        tool_call = types.SimpleNamespace(tool_name="web_search", completed=True, error=None)
        reporter = AsyncMock()

        await collect_progress(self._mock_stream(tool_calls=[tool_call]), reporter)

        events = [call.args[0] for call in reporter.call_args_list]
        assert [event.type for event in events] == ["tool_call", "tool_result"]
        assert events[-1].detail == {"tool_name": "web_search", "success": True}

    @pytest.mark.asyncio
    async def test_dedup_consecutive_same_tool_calls(self):
        """连续调用同一工具时，只发送第一条进度事件。"""
        from unittest.mock import MagicMock

        from utils.agents.progress import collect_progress

        tc1 = MagicMock()
        tc1.tool_name = "search"
        tc2 = MagicMock()
        tc2.tool_name = "search"
        tc3 = MagicMock()
        tc3.tool_name = "search"
        tc4 = MagicMock()
        tc4.tool_name = "execute"

        stream = self._mock_stream(tool_calls=[tc1, tc2, tc3, tc4])
        reporter = MagicMock()

        await collect_progress(stream, reporter)

        tool_calls = [c for c in reporter.call_args_list if c[0][0].type == "tool_call"]
        assert len(tool_calls) == 2, f"Expected 2 unique tool calls, got {len(tool_calls)}"
        assert tool_calls[0][0][0].detail["tool_name"] == "search"
        assert tool_calls[1][0][0].detail["tool_name"] == "execute"

    @pytest.mark.asyncio
    async def test_dedup_consecutive_same_subagents(self):
        """连续启动同一子代理时，只发送第一条进度事件。"""
        from unittest.mock import MagicMock

        from utils.agents.progress import collect_progress

        sa1 = MagicMock()
        sa1.name = "coder"
        sa2 = MagicMock()
        sa2.name = "coder"
        sa3 = MagicMock()
        sa3.name = "reviewer"

        stream = self._mock_stream(subagents=[sa1, sa2, sa3])
        reporter = MagicMock()

        await collect_progress(stream, reporter)

        subagent_calls = [c for c in reporter.call_args_list if c[0][0].type == "subagent_start"]
        assert len(subagent_calls) == 2, f"Expected 2 unique subagent events, got {len(subagent_calls)}"
        assert subagent_calls[0][0][0].detail["name"] == "coder"
        assert subagent_calls[1][0][0].detail["name"] == "reviewer"

    @pytest.mark.asyncio
    async def test_one_consumer_failure_does_not_block_others(self):
        from unittest.mock import MagicMock

        from utils.agents import cognitive as agents_mod

        class _FailingIter:
            def __aiter__(self):
                return self

            async def __anext__(self):
                raise RuntimeError("tool_call projection failed")

        mock_msg = MagicMock()
        mock_msg.text = MagicMock()
        mock_msg.text.__aiter__.return_value = iter([])

        stream = self._mock_stream(messages=[mock_msg])
        stream.tool_calls = _FailingIter()
        reporter = MagicMock()

        await agents_mod.collect_progress(stream, reporter)

        thinking_calls = [c for c in reporter.call_args_list if c[0][0].type == "thinking"]
        assert len(thinking_calls) == 1, "thinking event should still emit even if tool_calls fails"

    @pytest.mark.asyncio
    async def test_paragraph_split_text_delta(self):
        """文本按 \\n\\n 段落边界切分并发出 text_delta 事件。"""
        from unittest.mock import AsyncMock, MagicMock

        from utils.agents.progress import collect_progress

        text_chunks = iter(["段落一\n\n段落二\n\n"])

        mock_text = MagicMock()
        mock_text.__aiter__.return_value = text_chunks

        mock_msg = MagicMock()
        mock_msg.text = mock_text

        stream = self._mock_stream(messages=[mock_msg])
        reporter = AsyncMock()

        await collect_progress(stream, reporter)

        text_delta_calls = [c for c in reporter.call_args_list if c[0][0].type == "text_delta"]
        assert len(text_delta_calls) == 2, f"Expected 2 text_delta events, got {len(text_delta_calls)}"
        assert text_delta_calls[0][0][0].message == "段落一"
        assert text_delta_calls[1][0][0].message == "段落二"

    @pytest.mark.asyncio
    async def test_trailing_text_without_newline_is_buffered(self):
        """不含 \\n\\n 结尾的文本留在 buffer 中不发出。"""
        from unittest.mock import AsyncMock, MagicMock

        from utils.agents.progress import collect_progress

        mock_text = MagicMock()
        mock_text.__aiter__.return_value = iter(["未完结文本"])

        mock_msg = MagicMock()
        mock_msg.text = mock_text

        stream = self._mock_stream(messages=[mock_msg])
        reporter = AsyncMock()

        await collect_progress(stream, reporter)

        text_delta_calls = [c for c in reporter.call_args_list if c[0][0].type == "text_delta"]
        assert len(text_delta_calls) == 0, "Trailing text should be buffered, not emitted"

    @pytest.mark.asyncio
    async def test_tool_calling_message_emits_assistant_preamble(self):
        """带正文和工具调用的模型消息应产生用户可见的过程发言。"""
        from unittest.mock import AsyncMock, MagicMock

        from utils.agents.progress import collect_progress

        mock_text = MagicMock()
        mock_text.__aiter__.return_value = iter(["我先查询一下最新数据。"])

        class AwaitableToolCalls:
            def __await__(self):
                async def resolve():
                    return [{"name": "search", "args": {}}]

                return resolve().__await__()

        mock_msg = MagicMock()
        mock_msg.text = mock_text
        mock_msg.tool_calls = AwaitableToolCalls()
        reporter = AsyncMock()

        await collect_progress(self._mock_stream(messages=[mock_msg]), reporter)

        preambles = [call.args[0] for call in reporter.call_args_list if call.args[0].type == "assistant_preamble"]
        assert len(preambles) == 1
        assert preambles[0].message == "我先查询一下最新数据。"
        assert preambles[0].detail == {"tool_call_count": 1}

    @pytest.mark.asyncio
    async def test_terminal_message_does_not_emit_assistant_preamble(self):
        """无工具调用的终止消息只由最终回复链路发送。"""
        from unittest.mock import AsyncMock, MagicMock

        from utils.agents.progress import collect_progress

        mock_text = MagicMock()
        mock_text.__aiter__.return_value = iter(["这是最终答案。"])

        class AwaitableToolCalls:
            def __await__(self):
                async def resolve():
                    return []

                return resolve().__await__()

        mock_msg = MagicMock()
        mock_msg.text = mock_text
        mock_msg.tool_calls = AwaitableToolCalls()
        reporter = AsyncMock()

        await collect_progress(self._mock_stream(messages=[mock_msg]), reporter)

        assert not [call for call in reporter.call_args_list if call.args[0].type == "assistant_preamble"]


class TestChatAgentStreaming:
    """chat_agent 流式改造的集成测试。"""

    @pytest.mark.asyncio
    async def test_no_reporter_behavior_unchanged(self, monkeypatch):
        """不传 progress_reporter 时，chat_agent 行为与 ainvoke 时期一致。"""
        from unittest.mock import AsyncMock, MagicMock

        from utils.agents import cognitive as agents_mod

        mock_stream = MagicMock()
        mock_stream.abort = AsyncMock()
        mock_stream.output = AsyncMock(
            return_value={
                "messages": [
                    type("FakeAIMsg", (), {"type": "ai", "text": "hello", "content": "hello"})(),
                ],
                "user_id": "123",
                "group_id": None,
            }
        )

        mock_agent = MagicMock()
        mock_agent.astream_events = AsyncMock(return_value=mock_stream)

        monkeypatch.setattr(agents_mod, "create_deep_agent", MagicMock(return_value=mock_agent))
        monkeypatch.setattr(agents_mod, "build_agent_backend", MagicMock())
        monkeypatch.setattr(agents_mod, "agent_thread_id", MagicMock(return_value=uuid.uuid4()))
        monkeypatch.setattr(agents_mod.FrontierCognitive, "load_system_prompt", lambda *a, **kw: "You are a bot.")
        monkeypatch.setattr(agents_mod.FrontierCognitive, "extract_uni_messages", AsyncMock(return_value=[]))
        cognitive = agents_mod.FrontierCognitive()
        result = await cognitive.chat_agent(
            messages=[{"role": "user", "content": "hi"}],
            user_id="123",
            user_name="tester",
            progress_reporter=None,
        )

        assert isinstance(result, dict)
        assert "response" in result
        assert "total_time" in result
        assert "uni_messages" in result
        mock_agent.astream_events.assert_called_once()

    @pytest.mark.asyncio
    async def test_with_reporter_receives_events(self, monkeypatch):
        """传入 progress_reporter 时，collect_progress 应被调用。"""
        from unittest.mock import AsyncMock, MagicMock

        from utils.agents import cognitive as agents_mod

        mock_agent_output = {
            "messages": [
                type("FakeAIMsg", (), {"type": "ai", "text": "hello", "content": "hello"})(),
            ],
            "user_id": "123",
            "group_id": None,
        }

        mock_stream = MagicMock()
        mock_stream.abort = AsyncMock()

        async def _delayed_output():
            await asyncio.sleep(0)
            return mock_agent_output

        mock_stream.output = _delayed_output

        mock_agent = MagicMock()
        mock_agent.astream_events = AsyncMock(return_value=mock_stream)

        collector_called: list = []

        async def fake_collect(stream, reporter):
            collector_called.append((stream, reporter))

        monkeypatch.setattr(agents_mod, "create_deep_agent", MagicMock(return_value=mock_agent))
        monkeypatch.setattr(agents_mod, "build_agent_backend", MagicMock())
        monkeypatch.setattr(agents_mod, "agent_thread_id", MagicMock(return_value=uuid.uuid4()))
        monkeypatch.setattr(agents_mod, "collect_progress", fake_collect)
        monkeypatch.setattr(agents_mod.FrontierCognitive, "load_system_prompt", lambda *a, **kw: "You are a bot.")
        monkeypatch.setattr(agents_mod.FrontierCognitive, "extract_uni_messages", AsyncMock(return_value=[]))
        reporter = AsyncMock()

        cognitive = agents_mod.FrontierCognitive()
        result = await cognitive.chat_agent(
            messages=[{"role": "user", "content": "hi"}],
            user_id="123",
            user_name="tester",
            progress_reporter=reporter,
        )

        assert "response" in result
        assert len(collector_called) == 1, "collect_progress should be called once"
        assert collector_called[0][0] is mock_stream
        assert collector_called[0][1] is reporter

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("exception_type", "expected"),
        [
            (RuntimeError, "服务暂时不可用"),
            (model_errors.ModelTimeoutError, "请求超时"),
            (model_errors.ModelRateLimitError, "请求过于频繁"),
            (model_errors.ModelConnectionError, "无法连接"),
            (model_errors.ModelAuthenticationError, "配置或访问权限异常"),
            (model_errors.ModelPermissionDeniedError, "配置或访问权限异常"),
            (model_errors.ModelNotFoundError, "配置或访问权限异常"),
            (model_errors.ModelInvalidRequestError, "检查请求参数"),
            (model_errors.ContextOverflowError, "拆分任务"),
        ],
    )
    async def test_error_path_returns_fallback_and_cancels_progress(self, monkeypatch, exception_type, expected):
        """stream.output 抛出异常时，返回 fallback 响应并取消 progress_task。"""
        from unittest.mock import AsyncMock, MagicMock

        from utils.agents import cognitive as agents_mod

        mock_stream = MagicMock()
        mock_stream.abort = AsyncMock()
        mock_stream.output = AsyncMock(side_effect=exception_type("private provider details"))

        mock_agent = MagicMock()
        mock_agent.astream_events = AsyncMock(return_value=mock_stream)

        monkeypatch.setattr(agents_mod, "create_deep_agent", MagicMock(return_value=mock_agent))
        monkeypatch.setattr(agents_mod, "build_agent_backend", MagicMock())
        monkeypatch.setattr(agents_mod, "agent_thread_id", MagicMock(return_value=uuid.uuid4()))
        monkeypatch.setattr(agents_mod.FrontierCognitive, "load_system_prompt", lambda *a, **kw: "You are a bot.")

        reporter = AsyncMock()

        cognitive = agents_mod.FrontierCognitive()
        result = await cognitive.chat_agent(
            messages=[{"role": "user", "content": "hi"}],
            user_id="123",
            user_name="tester",
            progress_reporter=reporter,
        )

        assert isinstance(result, dict)
        assert "response" in result
        assert "uni_messages" in result
        assert "error" in result
        content = result["response"]["messages"][0].content
        assert expected in content
        assert "private provider details" not in content


@pytest.mark.asyncio
async def test_components_refresh_when_mcp_recovers_without_config_change(monkeypatch):
    registry = types.SimpleNamespace(direct_tools=[])
    initialize_calls = []

    async def initialize():
        initialize_calls.append(True)

    registry.initialize = initialize
    monkeypatch.setattr(cognitive_mod, "agent_tools", registry)
    monkeypatch.setattr(cognitive_mod, "build_document_subagent", lambda: object())
    agent = cognitive_mod.FrontierCognitive()
    await agent._prepare_components()
    document = agent.document_subagent
    assert agent.tools == []
    await agent._prepare_components()
    assert agent.document_subagent is document
    tool = types.SimpleNamespace(name="web_search_exa")
    registry.direct_tools = [tool]
    await agent._prepare_components()
    assert agent.tools == [tool]
    assert agent.document_subagent is document
    assert len(initialize_calls) == 3


@pytest.mark.asyncio
async def test_main_agent_owns_network_tools_with_read_only_errors(monkeypatch, tmp_path):
    captured = {}
    network_tools = [types.SimpleNamespace(name=name) for name in sorted(cognitive_mod.WEB_SEARCH_TOOL_NAMES)]
    query_tool = types.SimpleNamespace(name="get_china_earthquake")

    class DummyAgent:
        async def astream_events(self, input=None, **kwargs):
            return _FakeStream({"messages": [types.SimpleNamespace(type="ai", content="ok", artifact=None)]})

    def create(**kwargs):
        captured.update(kwargs)
        return DummyAgent()

    monkeypatch.setattr(cognitive_mod, "create_deep_agent", create)
    monkeypatch.setattr(cognitive_mod, "create_llm", lambda **kwargs: object())
    monkeypatch.setattr(cognitive_mod, "native_web_search_support", lambda *_args: (False, "test route"))
    monkeypatch.setattr(cognitive_mod, "agent_tools", types.SimpleNamespace(
        restricted_tools=[], is_read_only_tool=lambda tool: tool is query_tool,
    ))
    agent = object.__new__(cognitive_mod.FrontierCognitive)
    agent.tools = [*network_tools, query_tool]
    agent.document_subagent = {"name": "document-agent", "tools": []}
    agent.working_dir = str(tmp_path / "sandbox")
    result = await agent.chat_agent(
        messages=[{"role": "user", "content": "搜索最新消息"}], user_id="1", user_name="test",
    )
    assert result["status"] == "success"
    assert captured["tools"] == sorted(agent.tools, key=lambda tool: tool.name)
    assert captured["subagents"] == [agent.document_subagent]
    errors = next(item for item in captured["middleware"] if type(item).__name__ == "ToolErrorMiddleware")
    attempts = []

    async def limited(request):
        attempts.append(request.tool_call["name"])
        raise RuntimeError("429 private-credential")

    for tool in network_tools:
        request = types.SimpleNamespace(tool=tool, tool_call={"name": tool.name, "id": "search-1", "args": {}})
        reply = await errors.awrap_tool_call(request, limited)
        assert reply.status == "error"
        assert "停止继续搜索" in reply.content
        assert "private-credential" not in reply.content
    assert attempts == [tool.name for tool in network_tools]

    from utils.agents.tool_errors import ToolExecutionUncertainError

    async def unavailable(request):
        raise TimeoutError("private-credential")

    request = types.SimpleNamespace(tool=query_tool, tool_call={"name": query_tool.name, "id": "query", "args": {}})
    reply = await errors.awrap_tool_call(request, unavailable)
    assert reply.status == "error"
    assert "private-credential" not in reply.content
    for name in ("send_message", "unknown_tool"):
        request.tool_call["name"] = name
        with pytest.raises(ToolExecutionUncertainError):
            await errors.awrap_tool_call(request, unavailable)
