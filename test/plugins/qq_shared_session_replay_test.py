"""Replay public exchanges through the production session store using synthetic QQ messages."""

# ruff: noqa: S101

import json
from dataclasses import dataclass

import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session

from core.contracts.sessions import QqSessionKey
from core.infrastructure.database import Message, MessageDatabase, get_engine
from core.infrastructure.database.qq_group_history import QqGroupExchange
from core.infrastructure.database.qq_lifecycle import QqGroupReplyRef
from core.infrastructure.database.qq_sessions import QqSessionTurn


@dataclass(frozen=True)
class PublicExchange:
    speaker: int
    question: str
    reply: str


def selected(context, quote=None):
    exchanges = []
    for item in context.history:
        if not item.state_id.startswith("qq:group:turn:"):
            continue
        data = json.loads(item.content)
        question, answer = data["question"]["content"], data["reply"]["content"]
        if quote:
            if question == "[见当前消息的引用]":
                question = quote["content"]
            if answer == "[见当前消息的引用]":
                answer = quote["content"]
        exchanges.append(PublicExchange(int(data["sender"]["user_id"]), question, answer))
    return exchanges


@pytest.fixture
def db(tmp_path, monkeypatch):
    from core.infrastructure.database import store

    engine = get_engine(f"sqlite:///{tmp_path / 'replay.db'}")
    monkeypatch.setattr(store, "get_engine", lambda: engine)
    yield MessageDatabase()
    engine.dispose()


async def ask(db, seq, text, when, *, speaker=10, group=20, bot=99, quote=None):
    key = QqSessionKey(bot, group, speaker)
    row = await db.insert(when, seq, speaker, group, str(speaker), "user", text, bot_user_id=bot)
    payload = {"message_id": str(seq), "sender": {"user_id": str(speaker)}, "content": text}
    if quote is not None:
        payload["quote"] = quote
    assert await db.qq_sessions.enqueue(key, row.message_id)
    context = await db.qq_sessions.start(key, row.message_id, when, payload, limit=10)
    return row.message_id, context


async def deliver(db, trigger_id, seq, text, when, *, status="delivered", refs=None):
    with Session(db.engine) as session:
        question = session.get(Message, trigger_id)
        group, bot, speaker = question.group_id, question.bot_user_id, question.sender_user_id
    await db.qq_sessions.begin_delivery(trigger_id)
    await db.insert(when, seq, bot if group is not None else speaker, group, "机器人", "assistant", text,
                    bot_user_id=bot, sender_user_id=bot, session_trigger_id=trigger_id, delivery_status=status, text_sequences=refs)


@pytest.mark.parametrize("quoted_seq", [101, 102], ids=["quote-question", "quote-answer"])
async def test_cross_member_quote_finds_the_exchange_outside_the_recent_window(db, quoted_seq):
    weather = PublicExchange(10, "杭州周六会下雨吗？", "预报有雨，记得带伞。")
    first, _ = await ask(db, 101, weather.question, 1000)
    await deliver(db, first, 102, weather.reply, 2000)
    train, _ = await ask(db, 103, "去杭州还有高铁票吗？", 305_000, speaker=11)
    await deliver(db, train, 104, "下午那班有票。", 306_000)

    quote = {"message_id": str(quoted_seq), "content": weather.question if quoted_seq == 101 else weather.reply}
    _, context = await ask(db, 105, "那周日呢？", 307_000, speaker=12, quote=quote)
    assert selected(context, quote) == [weather]
    assert context.source_sequences == {"101", "102"}
    print(f"丙引用「{quote['content']}」 · 选中「{weather.question}」 → 「{weather.reply}」")



async def test_unquoted_followups_keep_recent_candidates_and_expire_them(db):
    weather = PublicExchange(10, "杭州周六会下雨吗？", "周六有雨。")
    first, _ = await ask(db, 201, weather.question, 1000)
    await deliver(db, first, 202, weather.reply, 2000)
    train = PublicExchange(11, "去杭州还有高铁票吗？", "下午那班有票。")
    second, context = await ask(db, 203, train.question, 3000, speaker=11)
    assert selected(context) == [weather]
    await deliver(db, second, 204, train.reply, 4000)
    _, context = await ask(db, 205, "那周日呢？", 5000, speaker=12)
    assert selected(context) == [weather, train]
    print("丙没有引用 · 候选为 " + " / ".join(item.question for item in selected(context)))
    _, later = await ask(db, 206, "有人在吗？", 400_000, speaker=13)
    assert selected(later) == []



async def test_scope_and_delivery_cutoff(db):
    for scope in ({"bot": 98}, {"group": 21}, {"group": None}):
        foreign, _ = await ask(db, 301, "其他会话", 1000, **scope)
        await deliver(db, foreign, 302, "其他会话的回复", 2000)
    dm, personal = await ask(db, 303, "继续私聊", 3000, group=None)
    assert [item.content for item in personal.history if item.role == "assistant"] == ["其他会话的回复"]
    await db.qq_sessions.silent(dm)
    _, other_person = await ask(db, 304, "另一个人的私聊", 3500, group=None, speaker=11)
    assert other_person.history == []

    unknown, _ = await ask(db, 305, "投递结果不明", 4000)
    await db.qq_sessions.begin_delivery(unknown)
    await db.qq_sessions.finish_without_text(unknown, "unknown", 4500)
    equal_time, _ = await ask(db, 306, "回执与追问同一毫秒", 5000)
    await deliver(db, equal_time, 307, "送达先后不明", 7000)
    delayed, _ = await ask(db, 308, "迟到的答复", 6000)
    _, context = await ask(db, 309, "还有呢？", 7000, speaker=12)
    await deliver(db, delayed, 310, "触发后才入库的答复", 8000)
    assert selected(context) == []
    _, context = await ask(db, 311, "引用同序号的外部回复", 9000, speaker=12, quote={"message_id": "302"})
    assert selected(context) == []


async def test_partial_text_needs_a_traceable_receipt_to_be_shared(db):
    confirmed = PublicExchange(10, "天气和天气图？", "周日晴。")
    first, _ = await ask(db, 501, confirmed.question, 1000)
    await deliver(db, first, 502, confirmed.reply, 2000, status="partial")
    missing_id, _ = await ask(db, 503, "没有平台序号的回复", 3000)
    await deliver(db, missing_id, None, "无法按 QQ 序号检查撤回", 4000)
    _, context = await ask(db, 504, "有什么消息？", 5000, speaker=12)
    assert selected(context) == [confirmed]


@pytest.mark.parametrize("hidden", ["question", "answer", "cancel", "rejoin"])
async def test_explicit_quote_respects_visibility_even_with_another_recent_turn(db, hidden):
    first, _ = await ask(db, 401, "旧问题", 1000)
    await deliver(db, first, 402, "旧回复", 2000)
    if hidden == "rejoin":
        await db.qq_lifecycle.membership(99, 20, 12, 3, active=False)
        await db.qq_lifecycle.membership(99, 20, 12, 4, active=True)
    elif hidden == "cancel":
        with Session(db.engine) as session:
            key = session.get(Message, first).platform_key
        await db.qq_lifecycle.cancel_ingress(key)
    else:
        await db.qq_lifecycle.recall(99, 20, 401 if hidden == "question" else 402)
    other, _ = await ask(db, 403, "另一个问题", 5000, speaker=11)
    await deliver(db, other, 404, "另一个回复", 6000)
    _, context = await ask(db, 405, "继续", 7000, speaker=12, quote={"message_id": "402"})
    assert selected(context) == []
    assert context.hide_quote


async def test_all_groups_share_confirmed_exchanges_across_restart(db):
    for group in (20, 21):
        question, _ = await ask(db, 601, f"群 {group} 的问题", 1000, group=group)
        await deliver(db, question, 602, f"群 {group} 的回复", 2000)
    reopened = MessageDatabase()
    for group in (20, 21):
        turn, shared = await ask(reopened, 603, "接着说", 3000, speaker=13, group=group)
        assert selected(shared) == [PublicExchange(10, f"群 {group} 的问题", f"群 {group} 的回复")]
        assert not await reopened.qq_sessions.enqueue(QqSessionKey(99, group, 13), turn)


@pytest.mark.parametrize("withdrawn", [702, 703])
async def test_multipart_quote_tracks_all_receipts_and_hides_recalled_snapshots(db, withdrawn):
    first, _ = await ask(db, 701, "两项安排", 1000)
    await deliver(db, first, 703, "上午排练，下午演出", 2000, refs=("702", "703"))
    turn, context = await ask(db, 704, "几点？", 3000, speaker=12, quote={"message_id": "702", "content": "上午排练"})
    assert selected(context) == [PublicExchange(10, "两项安排", "上午排练，下午演出")]
    assert context.source_sequences == {"701", "702", "703"}
    await db.qq_sessions.silent(turn)
    await db.qq_lifecycle.recall(99, 20, withdrawn)
    assert await db.select_by_msg_id(msg_id=703, group_id=20, bot_user_id=99) is None
    assert await db.qq_lifecycle.recalled(99, 20, [702, 703]) == {"702", "703"}
    _, context = await ask(db, 705, "再说一次", 4000, speaker=12, quote={"message_id": "702", "content": "快照"})
    assert context.hide_quote and not selected(context)
    assert all("上午排练" not in item.content for item in context.history)


async def test_late_receipt_is_ineligible_even_if_it_settled_before_history_read(db):
    old, _ = await ask(db, 801, "之前的问题", 1000)
    current = await db.insert(3000, 802, 12, 20, "丙", "user", "接着说", bot_user_id=99)
    await deliver(db, old, 803, "收到追问后才记下", 2000)
    key = QqSessionKey(99, 20, 12)
    assert await db.qq_sessions.enqueue(key, current.message_id)
    context = await db.qq_sessions.start(key, current.message_id, 3000, {"message_id": "802"}, limit=10)
    assert not selected(context)


async def test_existing_database_upgrade_and_indexed_group_lookup(db):
    seed, _ = await ask(db, 1, "个人历史", 1000)
    await deliver(db, seed, 2, "早期回复", 1100)
    with db.engine.begin() as conn:
        # Simulate a pre-Alembic deployment, before group history tables existed.
        conn.exec_driver_sql("DROP TABLE alembic_version")
        QqGroupReplyRef.__table__.drop(conn)
        QqGroupExchange.__table__.drop(conn)
    reopened = MessageDatabase()
    with Session(reopened.engine) as session:
        session_id = session.get(QqSessionTurn, seed).session_id
    _, newcomer = await ask(reopened, 3, "群里之前说过什么", 1200, speaker=12)
    assert not selected(newcomer)
    _, owner = await ask(reopened, 4, "接着之前的问题", 1300)
    assert any("早期回复" in item.content for item in owner.history)
    questions = range(10, 6010, 2)
    with reopened.engine.begin() as conn:
        conn.execute(Message.__table__.insert(), [
            {"id": row, "time": row, "msg_id": row, "platform_key": f"milky:99:group:20:{row}",
             "user_id": 10 if row % 2 == 0 else 99, "sender_user_id": 10 if row % 2 == 0 else 99,
             "bot_user_id": 99, "group_id": 20, "role": "user" if row % 2 == 0 else "assistant", "content": str(row)}
            for row in range(10, 6010)
        ])
        conn.execute(QqSessionTurn.__table__.insert(), [
            {"trigger_message_id": i, "session_id": session_id, "status": "settled", "queued_at_ms": i, "reply_message_id": i + 1}
            for i in questions
        ])
        conn.execute(QqGroupExchange.__table__.insert(), [
            {"trigger_id": i, "bot_id": 99, "group_id": 20, "delivered_at_ms": i + 1, "reply_id": i + 1} for i in questions
        ])
        conn.execute(QqGroupReplyRef.__table__.insert(), [
            {"platform_key": f"milky:99:group:20:{i + 1}", "trigger_id": i} for i in questions
        ])
        conn.exec_driver_sql("ANALYZE")
    statements = []

    def track(_conn, _cursor, sql, parameters, _context, _many):
        if "FROM qq_group_exchanges JOIN" in sql:
            statements.append((sql, parameters))

    from core.infrastructure.async_sqlite import _async_engine

    reader = _async_engine(reopened.engine.url).sync_engine
    event.listen(reader, "before_cursor_execute", track)
    try:
        _, context = await ask(reopened, 7000, "继续", 7000, speaker=12)
    finally:
        event.remove(reader, "before_cursor_execute", track)
    assert [turn.question for turn in selected(context)] == ["6006", "6008"]
    [(sql, parameters)] = statements
    with reopened.engine.connect() as conn:
        plan = conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, parameters).all()
    assert any("ix_qq_group_recent" in step[-1] for step in plan), plan


async def test_quote_and_media_selection_use_the_bot_account_in_a_shared_group(db):
    from core.adapters.milky import reply_context

    for bot in (99, 100):
        await db.insert(bot * 1000, 901, 10, 20, "甲", "user", f"账号 {bot} 的图片",
                        bot_user_id=bot, raw_segments_json='[{"type":"image","data":{}}]',
                        normalized_version=reply_context.NORMALIZED_VERSION, normalized_status="complete")
    quote, _ = await reply_context.load_message_context(
        object(), reply_context.MessageSource("99", "group", 20), 901, db, load_images=False,
    )
    assert quote["content"] == "账号 99 的图片"
    media = await db.select_recent_media_message(user_id=10, group_id=20, bot_user_id=99,
                                                before_time=110_000, after_time=1)
    assert media.bot_user_id == 99
    await db.qq_lifecycle.membership(99, 20, 10, 105, active=True)
    assert await db.select_recent_media_message(user_id=10, group_id=20, bot_user_id=99,
                                               before_time=110_000, after_time=1) is None


async def test_ordinary_group_quote_appears_only_in_the_current_input(db):
    first, _ = await ask(db, 901, "开始", 1000)
    await db.qq_sessions.silent(first)
    await db.insert(2000, 902, 11, 20, "乙", "user", "普通群消息", bot_user_id=99)
    _, context = await ask(db, 903, "这条呢", 3000, quote={"message_id": "902", "content": "普通群消息"})
    assert not context.hide_quote
    assert not selected(context)
    assert context.group_background == []


@pytest.mark.parametrize("sort", ["time", "relevance"])
async def test_multipart_recall_filters_fts_before_pagination(db, sort):
    query = "uniquephrase"
    with Session(db.engine) as session:
        if not db._can_use_fts(session, query):
            pytest.skip("FTS5 unavailable")
    await db.insert(500, 700, 10, 20, "user", "user", query, bot_user_id=99)
    trigger, _ = await ask(db, 701, "question", 1000)
    await deliver(db, trigger, 703, query, 2000, refs=("702", "703"))
    args = {"group_id": 20, "user_id": None, "bot_user_id": 99, "content_query": query, "sort": sort, "limit": 1}
    assert (await db.search_messages(**args))[0].msg_id == 703
    await db.qq_lifecycle.recall(99, 20, 702)
    assert [item.msg_id for item in await db.search_messages(**args)] == [700]
    details = await db.search_message_details(**args)
    assert [(item.message.msg_id, item.score is not None) for item in details] == [(700, True)]
    assert not await db.search_message_details(**args, offset=1)
