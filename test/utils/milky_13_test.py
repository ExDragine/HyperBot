# ruff: noqa: S101
"""Milky 1.3 application contracts using real adapter message types."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from nonebot.adapters.milky.event import GroupDisbandEvent

from core.adapters.milky import gateway as gateway_module
from core.adapters.milky import message as message_module
from core.adapters.milky.message_normalizer import normalize_segments
from core.application.qq.milky_tools import format_forwarded_messages, format_message
from core.contracts.agent_context import AgentContext


@pytest.mark.asyncio
async def test_markdown_survives_extraction_normalization_and_history_tools():
    content = "# 问题\n请解释 **WAL** 的作用。"
    segments = [{"type": "markdown", "data": {"content": content}}]
    text, images, audio, video = await message_module.message_extract(segments)
    assert (text, images, audio, video) == (content, [], [], [])
    result = await normalize_segments(None, segments)
    assert result.content == content
    assert "WAL" in format_message({"segments": segments})

    class Bot:
        async def get_forwarded_messages(self, **kwargs):
            return [SimpleNamespace(sender_name="Alice", time=123, segments=segments)]

    result = await normalize_segments(Bot(), [{"type": "forward", "data": {"forward_id": "f1"}}])
    assert result.derived_messages[0].content == content
    assert "WAL" in format_forwarded_messages(await Bot().get_forwarded_messages())


@pytest.mark.asyncio
async def test_unknown_incoming_segment_is_preserved_as_forward_compatible_text():
    segments = [{"type": "future_segment", "data": {"value": "opaque"}}]

    text, images, audio, video = await message_module.message_extract(segments)
    assert text == "[不支持的消息段:future_segment]"
    assert (images, audio, video) == ([], [], [])

    normalized = await normalize_segments(None, segments)
    assert normalized.content == "[不支持的消息段:future_segment]"
    assert "不支持的消息段:future_segment" in format_message({"segments": segments})


@pytest.mark.asyncio
async def test_markdown_wake_word_works_when_adapter_plaintext_is_empty(monkeypatch):
    seen = []

    async def active_check(text, words):
        seen.append(text)
        return True

    monkeypatch.setattr(gateway_module, "_message_gateway_blocked_by_access_policy", lambda *_: False)
    monkeypatch.setattr(gateway_module, "_get_wake_words", lambda *_: ["HyperBot"])
    monkeypatch.setattr(gateway_module, "_active_trigger_should_reply", active_check)
    event = SimpleNamespace(
        data=SimpleNamespace(group=SimpleNamespace(group_id=123), segments=[
            {"type": "markdown", "data": {"content": "HyperBot 请解释这张表"}},
        ]),
        get_user_id=lambda: "456", get_plaintext=lambda: "", is_tome=lambda: False, to_me=False,
    )
    assert await gateway_module.message_gateway(event, [])
    assert seen == ["HyperBot 请解释这张表"]


@pytest.mark.asyncio
async def test_group_disband_passes_nudge_matcher_and_is_handled_without_reply(monkeypatch):
    import nonebot

    monkeypatch.setattr(nonebot, "require", lambda *_args, **_kwargs: None)
    from core.adapters.milky import group_channel
    from plugins.agent import handlers as agent
    from plugins.playground import commands as playground

    membership = AsyncMock(return_value=True)
    db = SimpleNamespace(qq_lifecycle=SimpleNamespace(membership=membership))
    monkeypatch.setattr(agent.storage, "messages_db", db)
    monkeypatch.setattr(agent, "cancel_group_work", Mock())
    monkeypatch.setattr(group_channel, "withdraw", Mock())
    monkeypatch.setattr(agent, "clear_group_memory", AsyncMock())
    monkeypatch.setattr(agent, "send_messages", AsyncMock())
    event = GroupDisbandEvent(time=123, self_id=999, data={"group_id": 123, "operator_id": 456})
    assert not await playground._is_nudge(event)
    assert await agent._is_session_notice(event)
    await agent.handle_session_notice(event)
    membership.assert_awaited_once_with(999, 123, 0, 123, active=False)
    agent.cancel_group_work.assert_called_once_with(999, 123, user_id=None)
    group_channel.withdraw.assert_called_once_with(999, 123, actor=None, disband=True)
    agent.clear_group_memory.assert_awaited_once_with(999, 123)
    agent.send_messages.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("role,target,allowed", [("admin", 123, True), ("owner", 123, True),
                                               ("member", 123, False), (None, 123, False), ("admin", 999, False)])
async def test_persist_file_enforces_target_group_permission(load_tool_module, monkeypatch, role, target, allowed):
    module = load_tool_module("milky_file")
    calls = []

    async def persist(**kwargs):
        calls.append(kwargs)

    async def get_member(**_kwargs):
        return {"role": role}

    monkeypatch.setattr(module, "require_qq_bot", lambda context: SimpleNamespace(persist_group_file=persist, get_group_member_info=get_member))
    result = await module.persist_group_file(
        file_id="file-1", group_id=target,
        context=AgentContext(group_id=123, group_member_role=role, user_id='456'),
    )
    assert bool(calls) is allowed
    if allowed:
        assert calls == [{"group_id": 123, "file_id": "file-1"}]
        assert "永久" in result
    else:
        assert "群主或管理员" in result


@pytest.mark.asyncio
async def test_file_download_tool_passes_self_send_flag(load_tool_module, monkeypatch):
    module = load_tool_module("milky_file")
    calls = []

    async def download(**kwargs):
        calls.append(kwargs)
        return "https://example.com/file"

    monkeypatch.setattr(module, "require_qq_bot", lambda context: SimpleNamespace(get_private_file_download_url=download))
    await module.get_private_file_download_url(
        file_id="own-file", file_hash="hash", user_id=456, is_self_send=True,
    )
    assert calls == [{"user_id": 456, "file_id": "own-file", "file_hash": "hash", "is_self_send": True}]
