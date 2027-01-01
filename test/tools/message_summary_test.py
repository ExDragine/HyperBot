# ruff: noqa: S101

import inspect
import json
import types
from dataclasses import replace

import pytest

from core.contracts import ConversationRef
from core.contracts.agent_context import AgentContext
from core.infrastructure.database import Message


def _context(user_id: str, group_id=None):
    ref = ConversationRef("qq", "99", "group" if group_id else "private", str(group_id or user_id))
    return AgentContext(user_id, group_id, conversation=ref)


def _message(*, content: str = "这里提到了 Python 搜索功能", role: str = "user") -> Message:
    return Message(
        time=1714521600000,
        msg_id=88,
        user_id=111,
        group_id=123,
        user_name="Alice",
        role=role,
        content=content,
    )


@pytest.mark.asyncio
async def test_history_refs_survive_truncation_and_do_not_leak_foreign_scope(load_tool_module, monkeypatch):
    mod = load_tool_module("memory")
    message = replace(_message(content="很长的说明" * 100), **{"raw_segments_json": json.dumps([
        {"type": "text", "data": {"text": "说明"}},
        {"type": "image", "data": {"resource_id": "secret-resource", "temp_url": "https://secret.test"}},
        {"type": "file", "data": {"file_name": "report.txt", "file_size": 123}},
    ])})

    class Db:
        async def search_messages(self, **kwargs):
            return [message]

    monkeypatch.setattr(mod, "services_for", lambda _context: Db())
    for tool in [mod.get_recent_conversation, mod.search_messages]:
        result = await tool(context=_context(user_id='456', group_id=123), content_max_chars=100)
        assert '"segment_index":1' in result and '"segment_index":2' in result
        assert "report.txt" in result and "secret" not in result
        result = await tool(context=_context(user_id='111'), content_max_chars=100)
        assert "attachments=" not in result


@pytest.mark.asyncio
async def test_get_recent_conversation_is_current_scope_only_and_chronological(
    load_tool_module,
    monkeypatch,
):
    mod = load_tool_module("memory")
    captured = {}
    older = _message(content="先前消息")
    newer = replace(_message(content="当前消息", role="assistant"), **{"time": older.time + 1000, "msg_id": 89, "sender_user_id": 999}
    )

    class DummyMessageDb:
        async def search_messages(self, **kwargs):
            captured.update(kwargs)
            return [newer, older]

    monkeypatch.setattr(mod, "services_for", lambda _context: DummyMessageDb())
    result = await mod.get_recent_conversation(
        context=_context(user_id='456', group_id=123),
        limit=999,
        content_max_chars=5,
    )

    assert captured == {
        "bot_user_id": 99,
        "group_id": 123,
        "user_id": 456,
        "content_query": None,
        "target_user_id": None,
        "target_user_name": None,
        "msg_id": None,
        "start_time": None,
        "end_time": None,
        "role": None,
        "limit": 100,
        "offset": 0,
        "sort": "time",
    }
    assert result.index("先前消息") < result.index("当前消息")
    assert "user_id=999" in result


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [{}, {"sort": "relevance"}])
async def test_search_messages_forwards_filters_and_uses_relevance_for_query(load_tool_module, monkeypatch, options):
    mod = load_tool_module("memory")
    captured = {}

    class DummyMessageDb:
        async def search_messages(self, **kwargs):
            captured.update(kwargs)
            return [_message()]

    monkeypatch.setattr(mod, "services_for", lambda _context: DummyMessageDb())
    result = await mod.search_messages(
        query="Python",
        context=_context(user_id='456', group_id=123),
        target_user_name="Ali",
        role="user",
        limit=20,
        offset=10,
        content_max_chars=600,
        **options,
    )

    assert captured == {
        "bot_user_id": 99,
        "group_id": 123,
        "user_id": 456,
        "content_query": "Python",
        "target_user_id": None,
        "target_user_name": "Ali",
        "msg_id": None,
        "start_time": None,
        "end_time": None,
        "role": "user",
        "limit": 20,
        "offset": 10,
        "sort": "relevance",
    }
    assert "找到 1 条聊天记录（相关度，offset=10）" in result
    assert "msg_id=88" in result
    assert "user_id=111" in result
    assert "用户(Alice)" in result


@pytest.mark.asyncio
async def test_search_messages_without_filters_returns_recent_current_scope(load_tool_module, monkeypatch):
    mod = load_tool_module("memory")
    captured = {}

    class DummyMessageDb:
        async def search_messages(self, **kwargs):
            captured.update(kwargs)
            return [_message(role="assistant")]

    monkeypatch.setattr(mod, "services_for", lambda _context: DummyMessageDb())
    result = await mod.search_messages(context=_context(user_id='456', group_id=123))

    assert captured["group_id"] == 123
    assert captured["user_id"] == 456
    assert captured["content_query"] is None
    assert captured["sort"] == "time"
    assert captured["offset"] == 0
    assert "助手(Alice)" in result


@pytest.mark.asyncio
async def test_private_assistant_search_result_uses_true_sender_not_peer_scope(load_tool_module, monkeypatch):
    mod = load_tool_module("memory")
    message = Message(
        time=1714521600000,
        msg_id=88,
        user_id=456,
        sender_user_id=999,
        group_id=None,
        user_name="Assistant",
        role="assistant",
        content="你好",
    )

    class DummyMessageDb:
        async def search_messages(self, **_kwargs):
            return [message]

    monkeypatch.setattr(mod, "services_for", lambda _context: DummyMessageDb())
    result = await mod.search_messages(context=_context(user_id='456', group_id=None))

    assert "user_id=999" in result
    assert "user_id=456" not in result


@pytest.mark.asyncio
async def test_search_messages_parses_iso_time_and_clamps_page_options(load_tool_module, monkeypatch):
    mod = load_tool_module("memory")
    captured = {}

    class DummyMessageDb:
        async def search_messages(self, **kwargs):
            captured.update(kwargs)
            return [_message(content="x" * 200)]

    monkeypatch.setattr(mod, "services_for", lambda _context: DummyMessageDb())
    result = await mod.search_messages(
        context=_context(user_id='456', group_id=123),
        start_date="2026-07-20T00:00:00+08:00",
        end_date="2026-07-20",
        limit=999,
        offset=-3,
        content_max_chars=5,
    )

    assert captured["limit"] == 200
    assert captured["offset"] == 0
    assert captured["start_time"] < captured["end_time"]
    assert "x" * 100 not in result
    assert "x" * 99 + "…" in result


@pytest.mark.asyncio
async def test_search_messages_rejects_invalid_options_and_read_cap(load_tool_module):
    mod = load_tool_module("memory")
    config = _context(user_id='456', group_id=123)

    assert "需要提供 query" in await mod.search_messages(context=config, sort="relevance")
    assert "日期格式错误" in await mod.search_messages(context=config, start_date="not-a-date")
    assert "最多读取 1000 条" in await mod.search_messages(context=config, offset=1000)


@pytest.mark.asyncio
async def test_get_history_messages_is_locked_to_current_group_or_private_chat(load_tool_module, monkeypatch):
    mod = load_tool_module("memory")
    calls = []

    class DummyBot:
        async def get_history_messages(self, **kwargs):
            calls.append(kwargs)
            return [
                types.SimpleNamespace(
                    message_scene=kwargs["message_scene"],
                    peer_id=kwargs["peer_id"],
                    message_seq=1,
                    sender_id=456,
                    time=1714521600,
                    segments=[{"type": "text", "data": {"text": "old"}}],
                )
            ], 0

    monkeypatch.setattr(mod, "require_qq_bot", lambda context: DummyBot())
    group_result = await mod.get_history_messages(
        context=_context(user_id='456', group_id=123),
        limit=60,
    )
    private_result = await mod.get_history_messages(
        context=_context(user_id='456', group_id=None),
        start_message_seq=9,
    )

    assert calls == [
        {"message_scene": "group", "peer_id": 123, "start_message_seq": None, "limit": 30},
        {"message_scene": "friend", "peer_id": 456, "start_message_seq": 9, "limit": 10},
    ]
    assert "next_message_seq=0" in group_result
    assert "old" in private_result


def test_history_tool_accepts_only_pagination_and_injected_config(load_tool_module):
    mod = load_tool_module("memory")

    history_fields = set(inspect.signature(mod.get_history_messages).parameters)

    assert history_fields == {"context", "start_message_seq", "limit"}
    assert {"message_scene", "peer_id"}.isdisjoint(history_fields)

    recent_fields = set(inspect.signature(mod.get_recent_conversation).parameters)
    assert recent_fields == {"context", "limit", "content_max_chars"}


@pytest.mark.asyncio
async def test_memory_defaults_offer_short_previews_and_explicit_expansion(load_tool_module, monkeypatch):
    mod = load_tool_module("memory")
    limits = []

    class Store:
        async def search_messages(self, **kwargs):
            limits.append(kwargs["limit"])
            return [_message(content="记" * 600)]

    monkeypatch.setattr(mod, "services_for", lambda _context: Store())
    config = _context(user_id='456', group_id=123)
    for tool in (mod.get_recent_conversation, mod.search_messages):
        preview = await tool(context=config)
        expanded = await tool(context=config, limit=30, content_max_chars=700)
        assert "记" * 399 + "…" in preview
        assert "记" * 600 in expanded
    assert limits == [10, 30, 10, 30]
