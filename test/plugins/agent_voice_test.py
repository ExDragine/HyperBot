# ruff: noqa: S101

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nonebot.adapters.milky.bot import Bot
from nonebot.adapters.milky.event import MessageEvent
from nonebot.adapters.milky.message import Message
from nonebot.adapters.milky.model.common import Friend, FriendCategory
from nonebot.adapters.milky.model.message import IncomingMessage
from nonebug import App

from core.infrastructure.configs import SpeechRecognitionConfig
from core.infrastructure.media import speech_recognition as speech
from test.configuration import overrides


def _event():
    incoming = IncomingMessage(
        message_scene="friend",
        peer_id=456,
        message_seq=1,
        sender_id=456,
        time=0,
        segments=[
            {"type": "record", "data": {"resource_id": "voice", "temp_url": "https://example.com/a", "duration": 1}}
        ],
        friend=Friend(
            user_id=456,
            nickname="u",
            sex="unknown",
            qid="",
            remark="",
            category=FriendCategory(category_id=0, category_name="default"),
        ),
        group=None,
        group_member=None,
    )
    return MessageEvent(data=incoming, to_me=True, time=0, self_id="1", message=Message(), original_message=Message())


class _VoiceDatabase:
    def __init__(self, calls, captured):
        self.calls = calls
        self.captured = captured
        self.qq_sessions = SimpleNamespace(enqueue=AsyncMock(return_value=True), interrupt=AsyncMock())

    async def insert(self, **kwargs):
        self.captured["insert"] = kwargs
        return SimpleNamespace(inserted=True, message_id=101)

    async def prepare_message(self, *_args, **_kwargs):
        return []

    async def insert_media(self, **kwargs):
        self.calls.append("persist_audio")
        assert kwargs["media"][0].data == b"downloaded-voice"
        return []

    async def update_message_normalization(self, **kwargs):
        self.captured["update"] = kwargs


@pytest.mark.asyncio
@pytest.mark.parametrize("gate_allowed", [True, False])
@pytest.mark.parametrize("recognition_fails", [False, True])
async def test_voice_gate_precedes_download_and_asr_then_checks_and_persists_text(
    monkeypatch,
    gate_allowed,
    recognition_fails,
):
    import nonebot

    monkeypatch.setattr(nonebot, "require", lambda *_args, **_kwargs: None)
    from plugins.agent import handlers as agent

    calls, captured = [], {}

    async def download():
        calls.append("download")
        return b"downloaded-voice"

    async def extract(_segments):
        return "", [], [download], []

    async def gate(*_args):
        calls.append("gate")
        return gate_allowed

    async def recognize(data, **_kwargs):
        calls.append("asr")
        assert data == b"downloaded-voice"
        if recognition_fails:
            raise speech.SpeechRecognitionError("timeout")
        return speech.Transcription("明天北京的天气怎么样", 1, 0.1)

    async def process(context, _history, *, bot):
        calls.append("agent")
        captured["context"] = context

    monkeypatch.setattr(agent.storage, "messages_db", _VoiceDatabase(calls, captured))
    monkeypatch.setattr(agent, "message_extract", extract)
    monkeypatch.setattr(agent, "message_gateway", gate)
    monkeypatch.setattr(agent, "_process_queued_agent_request", process)
    monkeypatch.setattr(speech, "transcribe_audio", recognize)
    settings = SpeechRecognitionConfig(enabled=True)
    monkeypatch.setattr(overrides(), "SPEECH_RECOGNITION", settings)
    monkeypatch.setattr(overrides(), "SPEECH_RECOGNITION", settings)

    async with App().test_matcher() as ctx:
        adapter = ctx.create_adapter()
        bot = ctx.create_bot(base=Bot, info=None, adapter=adapter, self_id="1", auto_connect=False)
        ctx.receive_event(bot, _event())
        ctx.should_finished()

    if not gate_allowed:
        assert calls == ["gate"]
        return
    assert calls == ["gate", "download", "persist_audio", "asr", "agent"]
    assert captured["context"].audio == []
    assert captured["update"]["message_id"] == 101
    assert captured["update"]["raw_segments_json"] is None
    assert "语音" in captured["insert"]["content"]
    if recognition_fails:
        assert "识别失败" in captured["context"].text
    else:
        assert "明天北京的天气怎么样" in captured["update"]["content"]
