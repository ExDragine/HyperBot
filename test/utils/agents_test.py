# ruff: noqa: S101

import asyncio
import base64
import json
import os
import re
import types
from io import BytesIO
from typing import Any, Literal, cast

import pytest
from PIL import Image
from pydantic_ai import exceptions as model_errors

from utils import progress_messages as progress_mod
from utils.agent_protocol import AgentArtifact
from utils.agents import assistant as assistant_mod
from utils.agents import cognitive as cognitive_mod
from utils.agents import inputs as inputs_mod
from utils.agents import prompts as prompts_mod
from utils.agents import pydantic_runtime
from utils.agents import runtime as runtime_mod
from utils.agents import workspace as workspace_mod
from utils.agents.transcript import TurnMessage
from utils.providers.deepseek import agent_web as deepseek_web
from utils.providers.deepseek.agent_web import DeepSeekWebSearch
from utils.providers.deepseek.web import SEARCH_PROMPT_HINT
from utils.providers.web_search import WEB_SEARCH_PROMPT_HINT, WebSearch


def _standard_test_image_block() -> dict[str, str]:
    output = BytesIO()
    Image.new("RGB", (2, 2), "blue").save(output, format="PNG")
    return {
        "type": "image",
        "base64": base64.b64encode(output.getvalue()).decode(),
        "mime_type": "image/png",
    }

def _capture_turn(monkeypatch):
    captured = {}

    async def run(**kwargs):
        captured.update(kwargs)
        return {"messages": [TurnMessage(role="assistant", content="ok")]}

    monkeypatch.setattr(pydantic_runtime, "run_pydantic", run)
    return captured


def _capture_auxiliary(monkeypatch):
    captured = {}

    async def run(params, instructions, content, **kwargs):
        captured.update(params, content=content)
        return "ok"

    monkeypatch.setattr("utils.agents.pydantic_auxiliary.run_auxiliary", run)
    return captured



@pytest.mark.asyncio
async def test_assistant_agent_model_selection(monkeypatch):
    captured = _capture_auxiliary(monkeypatch)

    result = await assistant_mod.assistant_agent(user_prompt="hello", use_model="claude-3")
    assert captured["model"] == "claude-3"
    assert result == "ok"


def test_chat_engine_load_system_prompt_missing(monkeypatch):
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
    assert "# HyperBot QQ 全局操作规范" in prompt
    assert prompt.index("You are HyperBot.") < prompt.index("# HyperBot QQ 全局操作规范")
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
    assert "document-agent" not in prompt and "answer_task" not in prompt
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
async def test_extract_artifacts():
    from utils.alconna import UniMessage

    media = UniMessage.image(url="https://example.com/image.png")
    response = {
        "messages": [
            types.SimpleNamespace(role="tool", name="tool", artifact="payload"),
            types.SimpleNamespace(role="tool", name="mcp", artifact={"structured_content": {"ok": True}}),
            types.SimpleNamespace(role="tool", name="image", artifact=media),
            types.SimpleNamespace(role="assistant", content="ok"),
        ]
    }
    result = await cognitive_mod.ChatEngine.extract_artifacts(response)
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
        role="tool", name="send_media", artifact=[types.SimpleNamespace(type=kind, path=path)],
    )]}

    result = await cognitive_mod.ChatEngine.extract_artifacts(response)

    assert len(result) == 1
    assert result[0].kind == ("audio" if kind == "voice" else kind)
    assert result[0].path == str(path)


@pytest.mark.asyncio
async def test_extract_artifacts_accepts_neutral_tool_mapping_without_sdk_types():
    response = {
        "messages": [
            types.SimpleNamespace(
                role="tool",
                name="paint",
                artifact={"kind": "image", "data": b"image", "mime_type": "image/png"},
            )
        ]
    }

    result = await cognitive_mod.ChatEngine.extract_artifacts(response)

    assert result == [AgentArtifact(kind="image", data=b"image", mime_type="image/png")]


@pytest.mark.asyncio
async def test_extract_artifacts_supports_all_native_media_kinds_without_platform_messages():
    import base64

    response = {
        "messages": [
            types.SimpleNamespace(
                role="assistant",
                content=[
                    {"type": "image", "base64": base64.b64encode(b"image").decode(), "mime_type": "image/png"},
                    {"type": "audio", "url": "https://example.test/audio.ogg"},
                    {"type": "video", "url": "https://example.test/video.mp4"},
                    {"type": "file", "url": "https://example.test/report.txt", "name": "report.txt"},
                ],
            )
        ]
    }

    result = await cognitive_mod.ChatEngine.extract_artifacts(response)

    assert [artifact.kind for artifact in result] == ["image", "audio", "video", "file"]
    assert result[0].data == b"image"
    assert result[0].url is None
    assert result[1].url == "https://example.test/audio.ogg"
    assert result[3].name == "report.txt"
    assert all(isinstance(artifact, AgentArtifact) for artifact in result)


@pytest.mark.asyncio
async def test_extract_artifacts_includes_native_media_from_final_ai_message(monkeypatch):
    monkeypatch.setattr(
        cognitive_mod,
        "_native_media_artifact",
        lambda block: f"native:{block['type']}" if block.get("type") in {"image", "audio"} else None,
    )
    response = {
        "messages": [
            types.SimpleNamespace(role="assistant", content=[{"type": "image", "url": "https://example.test/a.png"}]),
            types.SimpleNamespace(
                role="assistant",
                content=[
                    {"type": "text", "text": "done"},
                    {"type": "audio", "url": "https://example.test/a.mp3"},
                ],
            ),
        ]
    }

    result = await cognitive_mod.ChatEngine.extract_artifacts(response)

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


def test_chat_engine_collects_direct_tools(monkeypatch):
    monkeypatch.setattr(cognitive_mod.agent_tools, "direct_tools", ["direct-tool"], raising=False)
    document_subagent = {"name": "document-agent", "description": "document", "tools": []}
    monkeypatch.setattr(cognitive_mod, "build_document_spec", lambda: document_subagent)

    chat_engine = cognitive_mod.ChatEngine()

    assert chat_engine.tools == ["direct-tool"]
    assert not hasattr(chat_engine, "memory_subagent")
    assert chat_engine.document_subagent is document_subagent
    assert not hasattr(chat_engine, "subagents")


def test_chat_engine_selects_registry_tools_for_explicit_capabilities(monkeypatch):
    calls = []

    def direct_tools_for(capabilities):
        calls.append(capabilities)
        return ["qq-direct"]

    monkeypatch.setattr(
        cognitive_mod,
        "agent_tools",
        types.SimpleNamespace(direct_tools_for=direct_tools_for),
    )
    chat_engine = cognitive_mod.ChatEngine.__new__(cognitive_mod.ChatEngine)
    chat_engine.tools = ["legacy-direct"]

    assert chat_engine._tools_for_capabilities(frozenset()) == ["legacy-direct"]
    assert chat_engine._tools_for_capabilities(frozenset({"qq:message"})) == ["qq-direct"]
    assert calls == [frozenset({"qq:message"})]


def test_bounded_subagents_use_dedicated_progress_messages():
    assert progress_mod.subagent_message("document-agent") == "正在阅读并整理文档…"


@pytest.mark.asyncio
async def test_assistant_agent_uses_basic_model_config(monkeypatch):
    captured = _capture_auxiliary(monkeypatch)

    monkeypatch.setattr(assistant_mod.EnvConfig, "BASIC_MODEL_PROVIDER", "anthropic_proxy")
    monkeypatch.setattr(assistant_mod, "model_supports", lambda *_args, **_kwargs: False)

    await assistant_mod.assistant_agent(user_prompt="hello", images=[b"image-bytes"])

    assert "use_responses_api" not in captured
    assert captured.get("provider") == "anthropic_proxy"
    assert "endpoint" not in captured
    assert "图片已省略" in captured["content"]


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
    captured = _capture_auxiliary(monkeypatch)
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

    async def locate(params, *args):
        captured.append(params)
        return "菲律宾海"

    monkeypatch.setattr(document, "create_agent_model", lambda **params: captured.append(params))
    monkeypatch.setattr("utils.agents.pydantic_auxiliary.run_auxiliary", locate)
    for module in (document, reverse_geocode):
        monkeypatch.setattr(module.EnvConfig, "BASIC_MODEL", "deepseek-flash" if model_provider == "deepseek" else "gpt-4")
        monkeypatch.setattr(module.EnvConfig, "BASIC_MODEL_PROVIDER", model_provider)
        monkeypatch.setattr(module.EnvConfig, "BASIC_REASONING_EFFORT", "low")

    document.build_document_spec()
    assert await reverse_geocode.reverse_geocode(15, 130) == "菲律宾海"

    assert [params["reasoning_effort"] for params in captured] == ["low", "low"]


@pytest.mark.asyncio
async def test_assistant_agent_uses_signal_model_config(monkeypatch):
    captured = _capture_auxiliary(monkeypatch)
    monkeypatch.setattr(assistant_mod.EnvConfig, "SIGNAL_MODEL", "signal-model")
    monkeypatch.setattr(assistant_mod.EnvConfig, "SIGNAL_MODEL_PROVIDER", "deepseek_signal")

    await assistant_mod.assistant_agent(user_prompt="hello", use_model="signal-model")

    assert captured["model"] == "signal-model"
    assert captured["provider"] == "deepseek_signal"
    assert "endpoint" not in captured


@pytest.mark.asyncio
async def test_assistant_agent_uses_daily_news_model_role(monkeypatch):
    captured = _capture_auxiliary(monkeypatch)
    monkeypatch.setattr(assistant_mod.EnvConfig, "DAILY_NEWS_MODEL", "deepseek-v4-flash")
    monkeypatch.setattr(assistant_mod.EnvConfig, "DAILY_NEWS_MODEL_PROVIDER", "deepseek_responses")

    await assistant_mod.assistant_agent(
        user_prompt="生成早报",
        use_model="deepseek-v4-flash",
        model_role="daily_news",
    )

    assert captured["model"] == "deepseek-v4-flash"
    assert captured["provider"] == "deepseek_responses"


def test_structured_text_output_validates_one_complete_draft():
    from pydantic import BaseModel

    from utils.structured_llm import structured_output

    class StructuredPayload(BaseModel):
        title: str
        count: int

    output, instructions = structured_output(StructuredPayload, {"method": "text_json"}, optional_draft=True)
    document = '{"title": "日报", "count": 2}'
    assert "StructuredPayload" in instructions
    assert output.output_function(document) == StructuredPayload(title="日报", count=2)
    assert output.output_function("untrusted prefix " + document) is None
    assert output.output_function(document + document) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("configured", "override", "expected"), [("", None, None), ("high", None, "high"), ("high", "low", "low")])
async def test_chat_agent_sends_only_explicit_effort_when_chat_completions(monkeypatch, configured, override, expected):

    from utils import llm_factory

    captured = _capture_turn(monkeypatch)

    def capturing_create_agent_model(**kwargs):
        captured.update(kwargs)

        class DummyModel:
            pass

        return DummyModel()

    monkeypatch.setattr(cognitive_mod, "create_agent_model", capturing_create_agent_model)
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

    chat_engine = cognitive_mod.ChatEngine.__new__(cognitive_mod.ChatEngine)
    chat_engine.tools = []

    await chat_engine.chat_agent(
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
    assert captured["state"]["messages"][0]["content"] == (
        "hi\n\n[图片已省略：当前模型不支持视觉输入]"
    )
    assert captured["state"]["audio_inputs"] == [b"audio"]


@pytest.mark.asyncio
@pytest.mark.parametrize("platform,expected_skills", [
    (None, []),
    ("qq", []),
    ("feishu", []),
])
async def test_chat_agent_uses_group_id_scoped_workspace(monkeypatch, tmp_path, platform, expected_skills):

    captured = _capture_turn(monkeypatch)
    monkeypatch.setattr(cognitive_mod, "create_agent_model", lambda **_kwargs: object())
    monkeypatch.setattr(
        cognitive_mod, "filter_messages_for_model_capabilities", lambda messages, *_args, **_kwargs: messages
    )

    chat_engine = cognitive_mod.ChatEngine.__new__(cognitive_mod.ChatEngine)
    chat_engine.tools = []
    chat_engine.document_subagent = cast(
        Any, {"name": "document-agent", "description": "document", "tools": []}
    )
    cast(Any, chat_engine).working_dir = str(tmp_path / "sandbox")
    conversation = (
        cognitive_mod.ConversationRef(platform=platform, account_id="bot", kind="group", conversation_id="123")
        if platform is not None else None
    )

    await chat_engine.chat_agent(
        messages=[{"role": "user", "content": "hi"}],
        user_id="u1",
        user_name="test",
        group_id=123,
        group_member_role="owner",
        conversation=conversation,
    )

    assert captured["memory_dir"] == str(tmp_path / "sandbox" / "memory" / "group-123")
    assert captured["state"].get("pinned_skills", []) == expected_skills
    assert ("hyperbot.message_context.v1" in captured["system_prompt"]) is (platform in (None, "qq"))
    assert "/memory/group-123/SOUL.md" not in captured["system_prompt"]
    assert captured["document"] is chat_engine.document_subagent
    assert (tmp_path / "sandbox" / "workspaces" / "group-123").is_dir()
    assert (tmp_path / "sandbox" / "memory").is_dir()
    assert captured["context"].workspace_dir == str(
        tmp_path / "sandbox" / "workspaces" / "group-123"
    )
    assert captured["context"].group_member_role == "owner"
    assert captured["context"] == cognitive_mod.AgentContext(
        user_id="u1",
        group_id=123,
        group_member_role="owner",
        workspace_dir=str(tmp_path / "sandbox" / "workspaces" / "group-123"),
        conversation=conversation,
        virtual_roots={"/memory/group-123/": str(tmp_path / "sandbox" / "memory" / "group-123")},
        blocked_virtual_paths=("/conversation_history/", "/.qq-turn/") if platform == "qq" else (),
    )


@pytest.mark.asyncio
async def test_chat_agent_without_local_tools_skips_platform_tools_and_delegation(
    monkeypatch, tmp_path
):
    captured = _capture_turn(monkeypatch)
    monkeypatch.setattr(cognitive_mod, "create_agent_model", lambda **_kwargs: object())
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

    chat_engine = cognitive_mod.ChatEngine.__new__(cognitive_mod.ChatEngine)
    chat_engine.tools = [types.SimpleNamespace(name="send_group_message")]
    chat_engine.document_subagent = cast(Any, {"name": "document-agent", "tools": []})
    cast(Any, chat_engine).working_dir = str(tmp_path / "sandbox")

    await chat_engine.chat_agent(
        messages=[{"role": "user", "content": "hi"}],
        user_id="news-job",
        user_name="Daily news",
        allow_local_tools=False,
        job_prompt="daily-news",
    )

    assert captured["tools"] == []
    assert "pinned_skills" not in captured["state"]
    assert captured["document"] is None
    prompt = captured["system_prompt"]
    assert "日报归档或预览" in prompt
    assert "QQ-only persona" not in prompt
    assert "hyperbot.message_context.v1" not in prompt
    assert "get_recent_conversation" not in prompt
    assert "这是 QQ 私聊" not in prompt
    assert prompt.count("不要在输出中使用 Markdown 链接。") == 1


def test_prepare_workspace_creates_empty_soul_memory(tmp_path):
    working_dir = tmp_path / "sandbox"
    memory_dir = working_dir / "memory" / "123"

    _, memory_path = workspace_mod.prepare_workspace(str(working_dir), "123")

    soul_md = memory_dir / "SOUL.md"
    assert soul_md.is_file()
    assert soul_md.read_bytes() == b""
    assert not (memory_dir / "AGENTS.md").exists()
    assert memory_path == str(memory_dir)


def test_prepare_workspace_recovers_non_utf8_soul_memory(tmp_path):
    working_dir = tmp_path / "sandbox"
    memory_dir = working_dir / "memory" / "123"
    memory_dir.mkdir(parents=True)
    soul_md = memory_dir / "SOUL.md"
    corrupt_content = b"# Agent memory\n" + b"\x80binary"
    soul_md.write_bytes(corrupt_content)

    _, memory_path = workspace_mod.prepare_workspace(str(working_dir), "123")

    assert soul_md.read_bytes() == b""
    backups = list(memory_dir.glob("SOUL.md.corrupt-*"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == corrupt_content
    assert memory_path == str(memory_dir)


def test_prepare_workspace_preserves_valid_utf8_soul_memory(tmp_path):
    working_dir = tmp_path / "sandbox"
    memory_dir = working_dir / "memory" / "123"
    memory_dir.mkdir(parents=True)
    soul_md = memory_dir / "SOUL.md"
    custom_content = "# 群聊 SOUL\n保留这段人设。"
    soul_md.write_text(custom_content, encoding="utf-8")

    workspace_mod.prepare_workspace(str(working_dir), "123")

    assert soul_md.read_text(encoding="utf-8") == custom_content
    assert list(memory_dir.glob("SOUL.md.corrupt-*")) == []


@pytest.mark.asyncio
async def test_chat_agent_uses_user_id_scoped_workspace_for_dm(monkeypatch, tmp_path):

    captured = _capture_turn(monkeypatch)
    monkeypatch.setattr(cognitive_mod, "create_agent_model", lambda **_kwargs: object())
    monkeypatch.setattr(
        cognitive_mod, "filter_messages_for_model_capabilities", lambda messages, *_args, **_kwargs: messages
    )

    chat_engine = cognitive_mod.ChatEngine.__new__(cognitive_mod.ChatEngine)
    chat_engine.tools = []
    cast(Any, chat_engine).working_dir = str(tmp_path / "sandbox")

    await chat_engine.chat_agent(
        messages=[{"role": "user", "content": "hi"}],
        user_id="u1",
        user_name="test",
        group_id=None,
    )

    workspace_key = runtime_mod.conversation_workspace_key("u1", None)
    assert captured["context"].workspace_dir == str(
        tmp_path / "sandbox" / "workspaces" / workspace_key
    )
    assert (tmp_path / "sandbox" / "workspaces" / workspace_key).is_dir()
    assert (tmp_path / "sandbox" / "memory" / workspace_key / "SOUL.md").read_bytes() == b""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("group_id", "conversation_kind", "conversation_id"),
    [(None, "private", "u1"), (123, "group", "g1")],
)
async def test_qq_common_tools_are_directly_available(
    monkeypatch, tmp_path, group_id, conversation_kind, conversation_id,
):
    captured = _capture_turn(monkeypatch)
    direct = types.SimpleNamespace(name="get_recent_conversation")
    paint = types.SimpleNamespace(name="get_paint")
    reminder = types.SimpleNamespace(name="create_reminder")
    private_file = types.SimpleNamespace(name="upload_private_file")
    account = types.SimpleNamespace(name="get_login_info")
    group = types.SimpleNamespace(name="set_group_name")
    registry = types.SimpleNamespace(
        direct_tools=[direct, paint, reminder, private_file, account, group],
        skill_tools=[paint, reminder, private_file, account, group],
        restricted_tools=[],
        split_qq_tools=lambda tools: ([direct], [paint, reminder, private_file, account, group]),
        tool_metadata={
            "get_paint": {"module": "paint"},
            "create_reminder": {"module": "reminder"},
            "upload_private_file": {"module": "milky_file"},
            "get_login_info": {"module": "milky_system"},
            "set_group_name": {"module": "milky_group"},
        },
        is_read_only_tool=lambda _tool: False,
    )
    monkeypatch.setattr(cognitive_mod, "agent_tools", registry)
    monkeypatch.setattr(cognitive_mod, "create_agent_model", lambda **_kwargs: object())
    monkeypatch.setattr(cognitive_mod, "native_web_search_support", lambda *_args: (False, "test route"))
    monkeypatch.setattr(cognitive_mod.ChatEngine, "load_system_prompt", staticmethod(lambda *_args, **_kwargs: "prompt"))

    chat_engine = cognitive_mod.ChatEngine.__new__(cognitive_mod.ChatEngine)
    chat_engine._component_revision = cognitive_mod.EnvConfig.REVISION
    chat_engine.working_dir = str(tmp_path / "sandbox")
    chat_engine.document_subagent = None

    await chat_engine.chat_agent(
        messages=[{"role": "user", "content": "画一只猫"}],
        user_id="u1",
        user_name="test",
        group_id=group_id,
        conversation=cognitive_mod.ConversationRef("qq", "bot", conversation_kind, conversation_id),
    )

    assert {"get_paint", "create_reminder", "upload_private_file", "get_login_info"} <= {
        tool.name for tool in captured["tools"]
    }
    assert "set_group_name" not in {tool.name for tool in captured["tools"]}


@pytest.mark.asyncio
async def test_chat_agent_passes_base_system_prompt_from_load_method(monkeypatch, tmp_path):
    captured = _capture_turn(monkeypatch)
    monkeypatch.setattr(cognitive_mod, "create_agent_model", lambda **_kwargs: object())
    monkeypatch.setattr(
        cognitive_mod, "filter_messages_for_model_capabilities", lambda messages, *_args, **_kwargs: messages
    )
    monkeypatch.setattr(
        cognitive_mod.ChatEngine, "load_system_prompt", staticmethod(lambda *_args, **_kwargs: "base prompt")
    )
    monkeypatch.setattr(cognitive_mod, "native_web_search_support", lambda *_args: (False, "test route"))

    chat_engine = cognitive_mod.ChatEngine.__new__(cognitive_mod.ChatEngine)
    chat_engine.tools = []
    cast(Any, chat_engine).working_dir = str(tmp_path / "sandbox")

    await chat_engine.chat_agent(
        messages=[{"role": "user", "content": "hi"}],
        user_id="u1",
        user_name="test",
    )

    assert captured["system_prompt"] == "base prompt"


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

    _capture_turn(monkeypatch)

    captured = {}

    def capturing_create_agent_model(**kwargs):
        captured.update(kwargs)

        class DummyModel:
            pass

        return DummyModel()

    monkeypatch.setattr(cognitive_mod, "create_agent_model", capturing_create_agent_model)
    monkeypatch.setattr(cognitive_mod, "provider_uses_responses_api", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(cognitive_mod.EnvConfig, "AGENT_CAPABILITY", "high")
    monkeypatch.setattr(
        cognitive_mod,
        "provider_request_overrides",
        lambda _model, _provider, *, user_id, cache_key: {"model_kwargs": {"prompt_cache_key": cache_key}},
    )

    chat_engine = cognitive_mod.ChatEngine.__new__(cognitive_mod.ChatEngine)
    chat_engine.tools = []

    await chat_engine.chat_agent(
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
    captured = _capture_turn(monkeypatch)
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
    monkeypatch.setattr(cognitive_mod, "create_agent_model", lambda **_kwargs: object())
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

    chat_engine = cognitive_mod.ChatEngine.__new__(cognitive_mod.ChatEngine)
    chat_engine.tools = [tool("zeta"), tool("alpha"), tool("query-z"), tool("query-a")]
    chat_engine.document_subagent = cast(Any, {"name": "document-agent", "tools": []})
    cast(Any, chat_engine).working_dir = str(tmp_path / "sandbox")

    await chat_engine.chat_agent(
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
    assert [tool.name for tool in captured["skill_tools"]] == ["ens_normal", "get_china_earthquake"]
    assert captured["document"] is chat_engine.document_subagent
    assert captured["system_prompt"].count("委派 document-agent") == 1
    assert "answer_task" not in captured["system_prompt"]
    assert "search_files" in captured["system_prompt"]


@pytest.mark.asyncio
@pytest.mark.parametrize("reload_during_gate", [False, True])
async def test_chat_agent_uses_consistent_model_config_and_timeout(monkeypatch, reload_during_gate):

    _capture_turn(monkeypatch)

    captured = {}

    async def capture_intent(_text):
        await asyncio.sleep(0)
        if reload_during_gate:
            monkeypatch.setattr(cognitive_mod.EnvConfig, "ADVAN_MODEL", "updated-model")
        return set()

    def filter_messages(messages, model, **_kwargs):
        captured["input_model"] = model
        return messages

    def capturing_create_agent_model(**kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(cognitive_mod, "create_agent_model", capturing_create_agent_model)
    monkeypatch.setattr(cognitive_mod, "filter_messages_for_model_capabilities", filter_messages)
    monkeypatch.setattr(cognitive_mod, "detect_browser_capture_intent", capture_intent)
    monkeypatch.setattr(cognitive_mod.EnvConfig, "ADVAN_MODEL", "initial-model")
    monkeypatch.setattr(cognitive_mod.EnvConfig, "AGENT_LLM_TIMEOUT_SECONDS", 1234, raising=False)

    chat_engine = cognitive_mod.ChatEngine.__new__(cognitive_mod.ChatEngine)
    chat_engine.tools = []
    cast(Any, chat_engine).working_dir = os.getcwd()

    await chat_engine.chat_agent(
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
    captured = _capture_turn(monkeypatch)
    monkeypatch.setattr(cognitive_mod, "create_agent_model", lambda **_kwargs: object())
    monkeypatch.setattr(
        cognitive_mod, "filter_messages_for_model_capabilities", lambda messages, *_args, **_kwargs: messages
    )
    monkeypatch.setattr(cognitive_mod, "provider_uses_responses_api", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(cognitive_mod, "native_web_search_support", lambda *_args: (supported, "test route"))
    if model is not None:
        monkeypatch.setattr(cognitive_mod.EnvConfig, "ADVAN_MODEL", model)

    chat_engine = cognitive_mod.ChatEngine.__new__(cognitive_mod.ChatEngine)
    chat_engine.tools = tools or []
    cast(Any, chat_engine).working_dir = str(tmp_path / "sandbox")

    await chat_engine.chat_agent(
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
async def test_daily_news_agent_uses_json_prompt_without_qq_persona_or_memory(monkeypatch, tmp_path, research):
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
    assert captured["profile"] == "daily-news"
    assert captured["state"]["pinned_skills"] == ["daily-news"]
    assert not captured["allow_local_tools"]
    assert any(isinstance(item, WebSearch) for item in captured["middleware"]) is research


@pytest.mark.asyncio
async def test_scheduled_task_leaves_final_delivery_to_dispatcher(monkeypatch, tmp_path):
    from utils.agents.group_turn import GroupRun
    from utils.agents.qq_turn import bind_turn

    with bind_turn(GroupRun("u1", 123, bot_id=42, scheduled=True)):
        captured = await _run_chat_agent_with_web_search(
            monkeypatch, tmp_path, supported=False, job_prompt="scheduled-task",
        )

    assert "将最终正文与工件交给调度器投递" in captured["system_prompt"]
    assert "send_plain_text" not in captured["system_prompt"]
    assert "这是 QQ 群聊" not in captured["system_prompt"]
    assert "document-agent" not in captured["system_prompt"]
    assert "本轮为群聊问答" not in captured["system_prompt"]
    assert captured["document"] is None
    assert "pinned_skills" not in captured["state"]


@pytest.mark.asyncio
async def test_chat_agent_injects_native_web_search_when_supported(monkeypatch, tmp_path):
    captured = await _run_chat_agent_with_web_search(monkeypatch, tmp_path, supported=True)

    assert {"type": "web_search"} not in captured["tools"]
    assert any(isinstance(item, WebSearch) for item in captured["middleware"])
    assert WEB_SEARCH_PROMPT_HINT not in captured["system_prompt"]
    assert deepseek_web.DEEPSEEK_WEB_SEARCH_PROMPT_HINT not in captured["system_prompt"]


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_tools", [True, False])
async def test_chat_agent_mounts_hosted_tools_independently_of_web_search(monkeypatch, tmp_path, allow_tools):
    from utils.providers.openai.hosted_tools import OpenAIHostedTools

    monkeypatch.setattr(cognitive_mod.EnvConfig, "ADVAN_MODEL_PROVIDER", "official")
    monkeypatch.setattr(cognitive_mod.EnvConfig, "LLM_PROVIDERS", {"official": {
        "type": "openai", "api_mode": "responses", "base_url": "https://api.openai.com", "native_web_search": False,
    }})
    captured = await _run_chat_agent_with_web_search(
        monkeypatch, tmp_path, model="gpt-5.4", supported=False, allow_local_tools=allow_tools,
    )
    assert any(isinstance(item, OpenAIHostedTools) for item in captured["middleware"]) is allow_tools
    assert not any(isinstance(item, WebSearch) for item in captured["middleware"])


@pytest.mark.asyncio
async def test_chat_agent_skips_web_search_when_route_unsupported(monkeypatch, tmp_path):
    captured = await _run_chat_agent_with_web_search(monkeypatch, tmp_path, supported=False)

    assert {"type": "web_search"} not in captured["tools"]
    assert not any(isinstance(item, WebSearch) for item in captured["middleware"])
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
    middleware = next(item for item in captured["middleware"] if isinstance(item, DeepSeekWebSearch))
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

    assert ("ens-weather" in captured["state"].get("pinned_skills", [])) is allow_local_tools
    assert "ens_professional" not in {item.name for item in captured["tools"]}
    assert bool(captured["skill_tools"]) is allow_local_tools


@pytest.mark.asyncio
async def test_chat_agent_never_installs_answer_rubric(monkeypatch, tmp_path):
    """Regression guard: the answer-rubric middleware was removed from the agent.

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
        assert "rubric" not in captured["state"]

    assert not hasattr(cognitive_mod, "ANSWER_RUBRIC")
    assert not hasattr(cognitive_mod.EnvConfig, "ANSWER_RUBRIC_ENABLED")
    assert not hasattr(cognitive_mod.EnvConfig, "ANSWER_RUBRIC_MAX_ITERATIONS")


def test_native_web_search_middleware_injects_provider_tool_at_model_boundary():
    request = types.SimpleNamespace(tools=[types.SimpleNamespace(name="local_tool")], system_message=None)

    def override(**changes):
        return types.SimpleNamespace(**{**request.__dict__, **changes})

    request.override = override
    captured = vars(WebSearch().prepare_request(request))
    assert captured["tools"][0].name == "local_tool"
    assert captured["tools"][1] == {"type": "web_search"}
    assert WEB_SEARCH_PROMPT_HINT in captured["system_message"].text


def test_native_web_search_middleware_injects_deepseek_chatbot_tools():
    request = types.SimpleNamespace(tools=[], system_message=None)

    def override(**changes):
        return types.SimpleNamespace(**{**request.__dict__, **changes})

    request.override = override
    captured = vars(DeepSeekWebSearch().prepare_request(request))
    assert captured["tools"] == [
        {"type": "deepseek_web_search"},
        {"type": "deepseek_read_url"},
    ]
    assert deepseek_web.DEEPSEEK_WEB_SEARCH_PROMPT_HINT in captured["system_message"].text


def test_deepseek_search_fallback_preserves_prompt_and_local_tools():
    class Request(types.SimpleNamespace):
        def override(self, **changes):
            return Request(**(vars(self) | changes))

    local = types.SimpleNamespace(name="local_lookup")
    request = Request(tools=[local], system_message=TurnMessage(role="system", content="Original system prompt"))
    middleware = DeepSeekWebSearch()
    from pydantic_ai.exceptions import ModelServerError, RetryModelRequest

    attempts = [middleware.prepare_request(request)]
    with pytest.raises(RetryModelRequest):
        middleware.on_model_error(ModelServerError("deepseek", "unavailable"))
    attempts.append(middleware.prepare_request(request))
    assert deepseek_web.DEEPSEEK_WEB_SEARCH_PROMPT_HINT in attempts[0].system_message.text
    assert attempts[1].tools == [local]
    assert attempts[1].system_message.text.startswith("Original system prompt")
    assert deepseek_web.DEEPSEEK_WEB_SEARCH_PROMPT_HINT not in attempts[1].system_message.text
    assert deepseek_web._DEEPSEEK_WEB_FALLBACK_HINT in attempts[1].system_message.text


@pytest.mark.parametrize("schema", ["hyperbot.qq_message.v1", "hyperbot.message_context.v1"])
def test_deepseek_search_followup_preserves_history_and_user_text(schema):
    def context(user_id, text):
        envelope = {"schema": schema, "sender": {"user_id": user_id}}
        if schema == "hyperbot.qq_message.v1":
            return TurnMessage(role="user", content=json.dumps({**envelope, "content": text}, ensure_ascii=False))
        return TurnMessage(role="user", content=f"{json.dumps(envelope, ensure_ascii=False)}\n{text}")

    topic = "恶魔叮的异色是什么颜色"
    current = TurnMessage(role="user", content="@555\n找一下")
    pinned = TurnMessage(role="user", content="排版说明", context_source="pinned_skill")
    previous = [context("123", f"@555\n{topic}"), context("789", "另一个人的话题")]

    class Request(types.SimpleNamespace):
        def override(self, **changes):
            return Request(**(vars(self) | changes))

    request = Request(tools=[], messages=[*previous, current, pinned], system_message=None)
    middleware = DeepSeekWebSearch()
    updated = middleware.prepare_request(request)

    assert updated.tools == [{"type": item} for item in middleware.tool_types]
    assert updated.messages == [*previous, current, pinned]
    assert current.content == "@555\n找一下"
    assert "找一下" not in updated.system_message.text


def test_skip_reply_updates_state_and_closes_model_loop():
    from utils.agents.pydantic_tools import EndTurn

    state = {}
    with pytest.raises(EndTurn):
        cognitive_mod.skip_reply("not_addressed", state=state)
    assert state["suppress_reply"] is True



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


@pytest.mark.asyncio
@pytest.mark.parametrize(("exception_type", "expected"), [
    (model_errors.ModelTimeoutError, "请求超时"),
    (model_errors.ModelRateLimitError, "请求过于频繁"),
    (model_errors.ModelConnectionError, "无法连接"),
    (model_errors.ModelAuthenticationError, "配置或访问权限异常"),
    (model_errors.ModelNotFoundError, "配置或访问权限异常"),
    (model_errors.ModelRequestRejectedError, "检查请求参数"),
    (model_errors.ModelContextWindowExceededError, "拆分任务"),
])
async def test_provider_errors_do_not_expose_private_details(monkeypatch, exception_type, expected):
    from utils.agents.execution import managed_agent_turn

    @managed_agent_turn
    async def turn(messages, user_id, user_name, group_id=None):
        raise exception_type("contract", "private provider details")

    result = await turn([], "123", "tester")
    content = result["response"]["messages"][0].content
    assert expected in content
    assert "private provider details" not in content


@pytest.mark.asyncio
async def test_components_refresh_when_tools_change_without_config_change(monkeypatch):
    registry = types.SimpleNamespace(direct_tools=[])
    monkeypatch.setattr(cognitive_mod, "agent_tools", registry)
    monkeypatch.setattr(cognitive_mod, "build_document_spec", lambda: object())
    agent = cognitive_mod.ChatEngine()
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


@pytest.mark.asyncio
async def test_main_agent_only_grants_read_retries_to_registered_objects(monkeypatch, tmp_path):
    network_tools = [types.SimpleNamespace(name=name) for name in (
        "deepseek_web_search", "web_search_exa", "tavily_search", "search_messages",
    )]
    query_tool = types.SimpleNamespace(name="get_china_earthquake")

    captured = _capture_turn(monkeypatch)
    monkeypatch.setattr(cognitive_mod, "create_agent_model", lambda **kwargs: object())
    monkeypatch.setattr(cognitive_mod, "native_web_search_support", lambda *_args: (False, "test route"))
    monkeypatch.setattr(cognitive_mod, "agent_tools", types.SimpleNamespace(
        restricted_tools=[], is_read_only_tool=lambda tool: tool is query_tool,
    ))
    agent = object.__new__(cognitive_mod.ChatEngine)
    agent.tools = [*network_tools, query_tool]
    agent.document_subagent = {"name": "document-agent", "tools": []}
    agent.working_dir = str(tmp_path / "sandbox")
    result = await agent.chat_agent(
        messages=[{"role": "user", "content": "搜索最新消息"}], user_id="1", user_name="test",
    )
    assert result["status"] == "success"
    assert captured["tools"] == sorted(agent.tools, key=lambda tool: tool.name)
    assert captured["document"] is agent.document_subagent
    assert captured["read_only_tools"] == {query_tool.name}
    assert "send_message" not in captured["read_only_tools"]


@pytest.mark.asyncio
async def test_skill_metadata_cache_uses_scanned_bytes_and_current_grant(monkeypatch, tmp_path):
    from pydantic_ai import Tool
    from pydantic_ai.capabilities import Capability

    from utils.agents import harness_skills, harness_workspace

    monkeypatch.setattr(harness_workspace, "PROJECT_ROOT", tmp_path)
    manifest = tmp_path / "skills" / "demo" / "SKILL.md"
    manifest.parent.mkdir(parents=True)

    def write(names):
        manifest.write_text(
            "---\nname: demo\ndescription: Read a sample.\nmetadata:\n"
            f"  include_tools: {names}\n---\nDemo.\n", encoding="utf-8",
        )

    async def load(*allowed):
        def sample() -> str:
            return "ok"

        workspace = harness_workspace.HarnessWorkspace(tmp_path / "work", tmp_path / "memory")
        turn = pydantic_runtime._Turn(
            model=None, system_prompt="", tools=[], state={"messages": []}, context=None,
            reporter=None, middleware=[], skill_tools=[Tool(sample, name=name) for name in allowed],
        )
        capabilities = await harness_skills.skill_capabilities(turn, workspace)
        assert workspace.scanned_manifest("/skills/unknown/SKILL.md") is None
        demo = next(cap for cap in capabilities if isinstance(cap, Capability) and cap.id == "demo")
        return set(demo.toolsets[0].tools)

    write("first second")
    assert await load("first") == {"first"}
    hits = harness_skills._declared_tools.cache_info().hits
    assert await load("second") == {"second"}
    assert harness_skills._declared_tools.cache_info().hits == hits + 1
    write("third")
    assert await load("first", "third") == {"third"}
