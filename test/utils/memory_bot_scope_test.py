"""Memory tools and both SQL search paths isolate QQ bot accounts."""

# ruff: noqa: S101

from unittest.mock import create_autospec

import pytest
from sqlalchemy import create_engine

from core.contracts import ConversationRef
from core.contracts.agent_context import AgentContext
from core.contracts.qq import QqServices
from core.infrastructure import database as db_module
from core.infrastructure.database import MessageDatabase
from core.infrastructure.database.fts import ensure_message_fts


@pytest.fixture
def database(monkeypatch):
    monkeypatch.setattr(db_module, "DATABASE_FILE", "sqlite://")
    database = MessageDatabase()
    database.engine = create_engine("sqlite://")
    database._attachments.engine = database.engine
    db_module.Message.metadata.create_all(database.engine)
    ensure_message_fts(database.engine)
    return database


async def _populate(database, group_id):
    for time, account, content in [
        (1000, 99, "needle visible"),
        (1001, 98, "needle other account"),
        (1002, None, "needle ambiguous owner"),
    ]:
        await database.insert(time, time, 10, group_id, "Alice", "user", content, bot_user_id=account)


@pytest.mark.asyncio
@pytest.mark.parametrize("group_id", [None, 20])
@pytest.mark.parametrize("sort", ["time", "relevance"])
@pytest.mark.parametrize("path", ["fts", "like", "fallback"])
async def test_database_search_and_details_filter_bot_before_pagination(database, monkeypatch, group_id, sort, path):
    await _populate(database, group_id)
    if path == "like":
        monkeypatch.setattr(database, "_can_use_fts", lambda _session, _query: False)
    elif path == "fallback":
        def unavailable(*_args, **_kwargs):
            raise RuntimeError("synthetic FTS failure")

        monkeypatch.setattr(database, "_search_messages_fts", unavailable)
        monkeypatch.setattr(database, "_search_messages_fts_details", unavailable)

    kwargs = {
        "group_id": group_id,
        "user_id": 10,
        "content_query": "needle",
        "sort": sort,
        "bot_user_id": 99,
        "limit": 1,
    }
    messages = await database.search_messages(**kwargs)
    details = await database.search_message_details(**kwargs)

    assert [message.content for message in messages] == ["needle visible"]
    assert [result.message.content for result in details] == ["needle visible"]
    if path == "fts":
        assert details[0].score is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("group_id", [None, 20])
async def test_memory_tools_use_bound_bot_for_recent_and_search(database, load_tool_module, group_id):
    await _populate(database, group_id)
    memory = load_tool_module("memory")
    host = create_autospec(QqServices, instance=True, spec_set=True)
    host.search_messages.side_effect = database.search_messages
    config = AgentContext(
        "10", group_id, conversation=ConversationRef("qq", "99", "group" if group_id else "private", str(group_id or 10)),
        qq_services=host,
    )

    recent = await memory.get_recent_conversation(context=config)
    search = await memory.search_messages(context=config, query="needle")

    for result in [recent, search]:
        assert "needle visible" in result
        assert "other account" not in result
        assert "ambiguous owner" not in result


@pytest.mark.asyncio
@pytest.mark.parametrize("bot_id", ["invalid", "", 0, True])
async def test_invalid_bound_bot_never_falls_back_to_unscoped_read(load_tool_module, bot_id):
    memory = load_tool_module("memory")
    host = create_autospec(QqServices, instance=True, spec_set=True)
    config = AgentContext(
        "10", conversation=ConversationRef("qq", bot_id, "private", "10"), qq_services=host,
    )
    assert "机器人上下文错误" in await memory.get_recent_conversation(context=config)
    assert "机器人上下文错误" in await memory.search_messages(context=config, query="needle")
    host.search_messages.assert_not_called()


@pytest.mark.asyncio
async def test_platform_history_selects_bound_bot(load_tool_module, monkeypatch):
    memory = load_tool_module("memory")
    selected = []

    class Bot:
        async def get_history_messages(self, **_kwargs):
            return [], None

    def get_bot(account):
        selected.append(account)
        return Bot()

    monkeypatch.setattr(memory, "require_qq_bot", lambda context: get_bot(context.bot_user_id))
    await memory.get_history_messages(context=AgentContext("10", conversation=ConversationRef("qq", "99", "private", "10")))
    assert selected == ["99"]
