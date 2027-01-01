# ruff: noqa: S101


import pytest

from core.contracts import AgentArtifact
from core.contracts.agent_context import AgentContext
from core.infrastructure.configs import SpeechSynthesisConfig
from core.infrastructure.media.media_access import MEDIA_ACCESS_DENIED
from core.infrastructure.media.speech_synthesis import SpeechSynthesisError, SynthesizedSpeech
from test.configuration import overrides


@pytest.fixture
def speech_tool(load_tool_module, monkeypatch):
    module = load_tool_module("speech")
    monkeypatch.setattr(overrides(), "SPEECH_SYNTHESIS", SpeechSynthesisConfig(enabled=True))
    monkeypatch.setattr(overrides(), "PAINT_WHITELIST_MODE", False)
    return module


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("backend", "name", "caption"),
    [("deepseek", "voice.wav", None), ("openai", None, "AI 合成语音")],
)
async def test_voice_is_an_automatic_artifact_without_an_extra_platform_send(
    speech_tool, monkeypatch, backend, name, caption,
):
    silk = b"\x02#!SILK_V3payload"

    async def synthesize(text, *, settings):
        assert text == "你好" and settings.enabled
        return SynthesizedSpeech(b"wav", silk, 0.2, 0.3)

    monkeypatch.setattr(overrides(), "SPEECH_SYNTHESIS", SpeechSynthesisConfig(enabled=True, backend=backend))
    monkeypatch.setattr(speech_tool, "synthesize_speech", synthesize)
    message, artifact = await speech_tool.get_speech("你好", context=AgentContext(user_id='123'))
    assert "自动发送" in message
    assert artifact == AgentArtifact("audio", silk, "audio/silk", name=name, caption=caption)


@pytest.mark.asyncio
async def test_disabled_and_untrusted_identity_never_infer(speech_tool, monkeypatch):
    async def unexpected(*_args, **_kwargs):
        pytest.fail("denied or disabled synthesis must not run")

    monkeypatch.setattr(speech_tool, "synthesize_speech", unexpected)
    monkeypatch.setattr(overrides(), "PAINT_WHITELIST_MODE", True)
    monkeypatch.setattr(overrides(), "PAINT_WHITELIST_PERSON_LIST", [123])
    text, artifact = await speech_tool.get_speech(
        "你好",
        context=AgentContext("456"),
    )
    assert text == MEDIA_ACCESS_DENIED and artifact is None
    monkeypatch.setattr(overrides(), "SPEECH_SYNTHESIS", SpeechSynthesisConfig())
    assert (await speech_tool.get_speech("你好"))[1] is None


@pytest.mark.asyncio
async def test_error_code_is_safe_and_has_no_artifact(speech_tool, monkeypatch):
    async def failure(*_args, **_kwargs):
        raise SpeechSynthesisError("timeout")

    monkeypatch.setattr(speech_tool, "synthesize_speech", failure)
    text, artifact = await speech_tool.get_speech("你好")
    assert "timeout" in text and artifact is None


@pytest.mark.asyncio
async def test_voice_has_its_own_user_rate_limit(speech_tool, monkeypatch):
    calls = []

    async def synthesize(*_args, **_kwargs):
        calls.append(True)
        return SynthesizedSpeech(b"wav", b"silk", 0.2, 0.3)

    monkeypatch.setattr(speech_tool, "synthesize_speech", synthesize)
    monkeypatch.setattr(
        overrides(),
        "SPEECH_SYNTHESIS",
        SpeechSynthesisConfig(
            enabled=True,
            rate_limit_max_requests=1,
        ),
    )
    await speech_tool.get_speech("你好", context=AgentContext(user_id='123'))
    text, artifact = await speech_tool.get_speech("你好", context=AgentContext(user_id='123'))
    assert "频繁" in text and artifact is None and len(calls) == 1


def test_model_cannot_set_identity_context_or_model_paths(speech_tool):
    from core.runtime.pydantic_tools import native_tool
    properties = native_tool(speech_tool.get_speech, None).tool_def.parameters_json_schema["properties"]
    assert not {"context", "user_id", "group_id", "model_dir"} & properties.keys()
