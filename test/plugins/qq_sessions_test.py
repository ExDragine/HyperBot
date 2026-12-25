"""Verify QQ session routing, delivery and recovery with an actual SQLite database."""

# ruff: noqa: S101

import asyncio
import json
import threading
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event
from sqlmodel import Session, select

from utils.agent_protocol import DeliveryReceipt, DeliveryStatus
from utils.agents.transcript import TurnMessage
from utils.database import Message, MessageDatabase, get_engine
from utils.database.qq_sessions import QqSessionKey, QqSessionTurn
from utils.delivery import DeliveryResult


@pytest.fixture
def database(tmp_path, monkeypatch):
    from utils.database import store

    url = f"sqlite:///{tmp_path / 'sessions.db'}"
    monkeypatch.setattr(store, "get_engine", lambda: get_engine(url))
    return MessageDatabase()


@pytest.fixture
def agent(database, monkeypatch):
    from plugins.agent import handlers

    monkeypatch.setattr(handlers.storage, "messages_db", database)
    monkeypatch.setattr(handlers, "QqToolProvider", lambda: SimpleNamespace(tools=lambda _capabilities: ()))
    return handlers


async def _user(database, sequence, text, *, group=20, user=10, bot=99, when=1_000):
    return (await database.insert(when, sequence, user, group, str(user), "user", text, bot_user_id=bot)).message_id


def _turn_row(database, trigger_id):
    with Session(database.engine) as session:
        return session.get(QqSessionTurn, trigger_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("wrong", [QqSessionKey(98, None, 10), QqSessionKey(99, None, 11), QqSessionKey(99, 20, 10)])
async def test_session_binding_is_checked_before_read_and_confirmed_write(database, wrong):
    sessions = database.qq_sessions
    owner = QqSessionKey(99, None, 10)
    trigger = await _user(database, 701, "hello", group=None)
    with pytest.raises(ValueError, match="trigger"):
        await sessions.enqueue(wrong, trigger)
    assert await sessions.enqueue(owner, trigger)
    with pytest.raises(ValueError, match="turn"):
        await sessions.start(wrong, trigger, 1000, {"content": "hello"}, limit=10)
    assert _turn_row(database, trigger).status == "queued"
    await sessions.start(owner, trigger, 1000, {"content": "hello"}, limit=10)
    await sessions.begin_delivery(trigger)
    with pytest.raises(ValueError, match="reply"):
        await database.insert(
            1100, 702, wrong.user_id, wrong.group_id, "bot", "assistant", "misdirected",
            bot_user_id=wrong.bot_id, session_trigger_id=trigger,
        )
    assert _turn_row(database, trigger).status == "sending"
    await database.insert(1100, 702, 10, None, "bot", "assistant", "ok", bot_user_id=99, session_trigger_id=trigger)
    assert _turn_row(database, trigger).status == "settled"


async def _run(agent, key, trigger_id, sequence, text, *, when=1000, quote=None):
    from plugins.agent.session_admission import reserve

    admission = reserve(key)
    assert await agent.storage.get_database().qq_sessions.enqueue(key, trigger_id)
    context = agent.AgentRequestContext(
        event=SimpleNamespace(self_id=str(key.bot_id)),
        user_id=str(key.user_id), user_name=str(key.user_id), group_id=key.group_id,
        event_id=sequence, message_id=trigger_id, msg_time=when, text=text, reply_to=quote,
        quoted_images=[], images=[], videos=[], direct_mention=True, admission=admission,
    )
    try:
        return await agent._process_agent_request(context)
    finally:
        await agent.storage.get_database().qq_sessions.interrupt(trigger_id)
        admission.release()


@pytest.mark.asyncio
async def test_personal_turns_bundle_the_interval_and_mark_replies_delivered_after_trigger(agent, database, monkeypatch):
    seen = {}

    class Cognitive:
        async def chat_agent(self, messages, **kwargs):
            seen[kwargs["user_text"]] = messages
            return {"response": {"messages": [TurnMessage(role="assistant", content="答复 " + kwargs["user_text"])]}}

    async def send(*_args):
        return DeliveryResult(attempted=1, sent=1, message_ids=(5_000 + len(seen),))

    monkeypatch.setattr(agent, "chat_engine", Cognitive())
    monkeypatch.setattr(agent, "send_messages", send)
    alice = QqSessionKey(99, 20, 10)
    bob = QqSessionKey(99, 20, 11)
    await _user(database, 900, "首次触发前")
    first = await _user(database, 901, "部署")
    await _user(database, 902, "先部署到测试环境")
    other = await _user(database, 903, "日志在哪里", user=11)
    await _user(database, 904, "生产库有写入", user=12)
    await _user(database, 905, "另一个机器人", bot=98)
    await _user(database, 906, "另一个群", group=21)
    await _user(database, 907, "私聊内容", group=None)
    follow_up = await _user(database, 908, "怎么回滚")
    await _user(database, 909, "触发后到达", when=900)

    assert await _run(agent, alice, first, 901, "部署")
    assert await _run(agent, bob, other, 903, "日志在哪里")
    assert await _run(agent, alice, follow_up, 908, "怎么回滚")
    assert len(seen["部署"]) == len(seen["日志在哪里"]) == 1
    assert json.loads(seen["部署"][-1]["content"][0]["text"])["session"]["own_messages"] == []
    messages = seen["怎么回滚"]
    assert [message["role"] for message in messages] == ["user", "assistant", "user"]
    assert messages[1]["content"] == "答复 部署"
    current = json.loads(messages[-1]["content"][0]["text"])
    assert current["sender"]["user_id"] == "10"
    assert [item["content"] for item in current["session"]["own_messages"]] == ["先部署到测试环境"]
    assert [item["content"] for item in current["session"]["group_background"]] == ["日志在哪里", "生产库有写入"]
    prior = _turn_row(database, first)
    assert prior.status == "settled"
    assert _turn_row(database, follow_up).previous_trigger_id == first
    assert current["session"]["replies_delivered_after_trigger"] == [
        {"reply_row_id": prior.reply_message_id, "delivered_at_ms": prior.delivered_at_ms}
    ]
    assert json.loads(messages[0]["content"])["reply_receipt"]["reply_row_id"] == prior.reply_message_id
    assert "群聊背景" not in _turn_row(database, follow_up).input_json
    assert "生产库有写入" not in _turn_row(database, follow_up).input_json


async def test_group_history_reaches_qq_agent_by_default_and_keeps_the_requesting_member(agent, database, monkeypatch):
    import time

    seen = []

    async def chat(messages, **kwargs):
        seen.append((messages, kwargs))
        return {"response": {"messages": [TurnMessage(role="assistant", content="确认安排")]}}

    alice, bob = QqSessionKey(99, 20, 10), QqSessionKey(99, 20, 11)
    monkeypatch.setattr(agent, "chat_engine", SimpleNamespace(chat_agent=chat))
    monkeypatch.setattr(agent, "send_messages", AsyncMock(return_value=DeliveryResult(1, 1, message_ids=(42, 43))))
    first = await _user(database, 41, "周日排练")
    assert await _run(agent, alice, first, 41, "周日排练")
    monkeypatch.setattr(agent, "send_messages", AsyncMock(return_value=DeliveryResult(1, 1, message_ids=(45,))))
    now = time.time_ns() // 1_000_000 + 1
    second = await _user(database, 44, "那几点？", when=now, user=11)
    assert await _run(agent, bob, second, 44, "那几点？", when=now, quote={"message_id": "42", "content": "确认"})
    (history, current), kwargs = seen[-1]
    assert json.loads(history["content"])["sender"]["user_id"] == "10"
    assert json.loads(history["content"])["question"]["content"] == "周日排练"
    assert json.loads(current["content"][0]["text"])["sender"]["user_id"] == "11"
    assert kwargs["user_id"] == "11"
    assert "周日排练" not in _turn_row(database, second).input_json


async def test_recall_of_shared_source_while_generating_stops_delivery(agent, database, monkeypatch):
    from nonebot.adapters.milky.event import MessageRecallEvent

    alice, bob = QqSessionKey(99, 20, 10), QqSessionKey(99, 20, 11)
    first = await _user(database, 71, "排练时间")
    await database.qq_sessions.enqueue(alice, first)
    await database.qq_sessions.start(alice, first, 1000, {"message_id": "71"}, limit=5)
    await database.qq_sessions.begin_delivery(first)
    await database.insert(2000, 72, 99, 20, "机器人", "assistant", "周日", bot_user_id=99, session_trigger_id=first)
    followup = await _user(database, 73, "几点？", user=11, when=3000)
    started, release = asyncio.Event(), asyncio.Event()

    async def chat(messages, **kwargs):
        assert json.loads(messages[0]["content"])["reply"]["content"] == "周日"
        started.set()
        await release.wait()
        return {"response": {"messages": [TurnMessage(role="assistant", content="继续")]}}

    send = AsyncMock()
    monkeypatch.setattr(agent, "chat_engine", SimpleNamespace(chat_agent=chat))
    monkeypatch.setattr(agent, "send_messages", send)
    async with asyncio.timeout(8), asyncio.TaskGroup() as tasks:
        run = tasks.create_task(_run(agent, bob, followup, 73, "几点？", when=3000))
        await started.wait()
        await agent.handle_session_notice(MessageRecallEvent(time=4, self_id=99, data={
            "message_scene": "group", "peer_id": 20, "sender_id": 10, "message_seq": 71,
            "operator_id": 10, "display_suffix": "",
        }))
        release.set()
    assert not run.result()
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_reopen_preserves_personal_history_and_closes_unfinished_turns(database):
    store = database.qq_sessions
    key = QqSessionKey(99, None, 10)
    finished = await _user(database, 201, "first question", group=None)
    awaiting = await _user(database, 202, "waiting", group=None)
    sending = await _user(database, 203, "sending", group=None)
    next_id = await _user(database, 204, "continue", group=None)
    assert await store.enqueue(key, finished)
    assert not await store.enqueue(key, finished)
    await store.start(key, finished, 1_000, {"content": "first question"}, limit=10)
    await store.begin_delivery(finished)
    reply = await database.insert(
        1_100, 205, 10, None, "Assistant", "assistant", "confirmed", bot_user_id=99,
        session_trigger_id=finished,
    )
    await store.enqueue(key, awaiting)
    await store.enqueue(key, sending)
    await store.start(key, sending, 1_000, {"content": "sending"}, limit=10)
    await store.begin_delivery(sending)
    database.engine.dispose()

    reopened = MessageDatabase()
    await reopened.qq_sessions.interrupt()
    assert _turn_row(reopened, finished).reply_message_id == reply.message_id
    assert _turn_row(reopened, awaiting).status == "failed"
    assert _turn_row(reopened, sending).status == "unknown"
    await reopened.qq_sessions.enqueue(key, next_id)
    context = await reopened.qq_sessions.start(key, next_id, 1_000, {"content": "continue"}, limit=10)
    assert [message.role for message in context.history] == ["user", "assistant", "user"]
    assert context.history[1].content == "confirmed"
    assert json.loads(context.history[-1].content)["turn_status"] == "unknown"
    assert context.group_background == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [DeliveryStatus.PARTIAL, DeliveryStatus.FAILED, DeliveryStatus.UNKNOWN])
async def test_only_confirmed_delivery_is_linked_to_trigger(agent, database, monkeypatch, status):
    key = QqSessionKey(99, 20, 10)
    trigger_id = await _user(database, 600, "trigger")

    class Cognitive:
        async def chat_agent(self, *_args, **_kwargs):
            return {"response": {"messages": [TurnMessage(role="assistant", content="reply")]}}

    monkeypatch.setattr(agent, "chat_engine", Cognitive())

    async def send(_delivery, _target, _response):
        assert _turn_row(database, trigger_id).status == "sending"
        confirmed = "部分送达的文字" if status == DeliveryStatus.PARTIAL else None
        return DeliveryReceipt(status, delivered_text=confirmed, text_message_refs=())

    monkeypatch.setattr(agent.QqDelivery, "send", send)
    assert not await _run(agent, key, trigger_id, 600, "trigger")
    turn = _turn_row(database, trigger_id)
    assert turn.delivery_status == status.value
    assert turn.status == ("settled" if status == DeliveryStatus.PARTIAL else status.value)
    with Session(database.engine) as session:
        row = session.exec(select(Message).where(Message.role == "assistant")).first()
        if status == DeliveryStatus.PARTIAL:
            assert row.id == turn.reply_message_id
            assert row.content == "部分送达的文字"
        else:
            assert row is None
            assert turn.reply_message_id is None


@pytest.mark.asyncio
async def test_private_review_has_its_own_deadline_and_returns_unused_time(agent, database, monkeypatch):
    from plugins.agent import private_conversation
    from plugins.agent.session_admission import reserve
    from utils.agents.private_turn import private_run

    key = QqSessionKey(99, None, 10)
    trigger = await _user(database, 699, "verify", group=None)
    await database.qq_sessions.enqueue(key, trigger)
    admission = reserve(key)
    context = agent.AgentRequestContext(
        event=SimpleNamespace(self_id="99"), user_id="10", user_name="Alice", group_id=None,
        event_id=699, message_id=trigger, msg_time=1_000, text="verify",
        quoted_images=[], images=[], videos=[], direct_mention=True, admission=admission,
    )
    deadlines = []

    async def chat(*_args, **_kwargs):
        deadlines.append(context.private_deadline.when())
        private_run.get().record_read("count", True, "42")
        return {"response": {"messages": [TurnMessage(role="assistant", content="42")]}}

    async def decide(self, _prompt, _content, schema, **_kwargs):
        deadlines.append(context.private_deadline.when())
        await asyncio.sleep(0.05)
        return schema(passed=True)

    async def send(*_args):
        deadlines.append(context.private_deadline.when())
        return DeliveryResult(attempted=1, sent=1, message_ids=(7100,))

    monkeypatch.setattr(agent, "chat_engine", SimpleNamespace(chat_agent=chat))
    monkeypatch.setattr(agent, "send_messages", send)
    monkeypatch.setattr(private_conversation.DecisionLLM, "structured", decide)
    monkeypatch.setattr(private_conversation.EnvConfig, "PRIVATE_REVIEW_TIMEOUT_SECONDS", 7)
    try:
        await agent._process_queued_agent_request(context, [], bot=object())
    finally:
        await database.qq_sessions.interrupt(trigger)
        admission.release()
    before, reviewing, sending = deadlines
    assert reviewing == before + 7
    assert before + 0.04 < sending < reviewing
    assert _turn_row(database, trigger).status == "settled"


@pytest.mark.asyncio
async def test_timeout_during_delivery_stays_unknown_and_does_not_send_another_reply(agent, database, monkeypatch):
    from plugins.agent.session_admission import reserve

    key = QqSessionKey(99, None, 10)
    trigger_id = await _user(database, 700, "trigger", group=None)
    await database.qq_sessions.enqueue(key, trigger_id)
    admission = reserve(key)
    context = agent.AgentRequestContext(
        event=SimpleNamespace(self_id="99"), user_id="10", user_name="Alice", group_id=None,
        event_id=700, message_id=trigger_id, msg_time=1_000, text="trigger",
        quoted_images=[], images=[], videos=[], direct_mention=True, admission=admission,
    )

    async def send(*_args):
        await asyncio.Future()

    mock_send = AsyncMock(side_effect=send)
    response = {"response": {"messages": [TurnMessage(role="assistant", content="reply")]}}
    monkeypatch.setattr(agent, "chat_engine", SimpleNamespace(chat_agent=AsyncMock(return_value=response)))
    monkeypatch.setattr(agent, "send_messages", mock_send)
    monkeypatch.setattr(agent.EnvConfig, "AGENT_JOB_TIMEOUT_SECONDS", 1)
    try:
        await agent._process_queued_agent_request(context, [], bot=object())
    finally:
        await database.qq_sessions.interrupt(trigger_id)
        admission.release()

    mock_send.assert_awaited_once()
    assert _turn_row(database, trigger_id).status == "unknown"


@pytest.mark.asyncio
@pytest.mark.parametrize("slow_stage", ["media", "normalization"])
async def test_ingress_orders_same_user_even_when_later_media_is_ready_first(agent, database, monkeypatch, slow_stage):
    from plugins.agent.message_normalizer import NormalizedMessage

    first_preparing = asyncio.Event()
    second_prepared = asyncio.Event()
    release_first = asyncio.Event()
    called = []

    async def extract(segments):
        text = segments[0]["data"]["text"]

        async def download():
            if text == "first" and slow_stage == "media":
                first_preparing.set()
                await release_first.wait()
            elif text == "second":
                second_prepared.set()

        return text, [download], [], []

    async def normalize(_bot, segments):
        if segments[0]["data"]["text"] == "first" and slow_stage == "normalization":
            first_preparing.set()
            await release_first.wait()
        return NormalizedMessage("", "[]", [])

    async def download(lazy, *_args):
        await lazy[0]()
        return [], [], []

    class Cognitive:
        async def chat_agent(self, _messages, **kwargs):
            called.append(kwargs["user_text"])
            return {"response": {"messages": [TurnMessage(role="assistant", content="回复")]}}

    monkeypatch.setattr(agent, "chat_engine", Cognitive())
    bot = SimpleNamespace(self_id="99", send_group_message_reaction=AsyncMock())
    monkeypatch.setattr(agent, "message_extract", extract)
    monkeypatch.setattr(agent, "message_gateway", AsyncMock(return_value=True))
    monkeypatch.setattr(agent, "normalize_segments", normalize)
    monkeypatch.setattr(agent, "download_media", download)
    monkeypatch.setattr(agent, "send_messages", AsyncMock(return_value=DeliveryResult(attempted=1, sent=1)))
    monkeypatch.setattr(agent, "sender_names_from_milky_message", lambda _message: ("user", None, None))

    def event(sequence, text, user=10):
        return SimpleNamespace(
            self_id="99", get_user_id=lambda: str(user), is_tome=lambda: True,
            data=SimpleNamespace(
                message_seq=sequence, group=SimpleNamespace(group_id=20),
                segments=[{"type": "text", "data": {"text": text}}],
            ),
        )

    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        tasks.create_task(agent.handle_common(bot, event(1, "first")))
        await first_preparing.wait()
        tasks.create_task(agent.handle_common(bot, event(2, "second")))
        await second_prepared.wait()
        await agent.handle_common(bot, event(3, "another user", user=11))
        assert called == ["another user"]
        release_first.set()

    assert called == ["another user", "first", "second"]
    with Session(database.engine) as session:
        triggers = session.exec(select(Message.id).where(Message.role == "user").order_by(Message.id)).all()
    assert _turn_row(database, triggers[1]).previous_trigger_id == triggers[0]


@pytest.mark.asyncio
async def test_recall_hides_cached_quote_and_snapshot_even_when_notice_precedes_insert(agent, database):
    from nonebot.adapters.milky.event import MessageRecallEvent

    from plugins.agent.reply_context import MessageSource, load_message_context

    async def recall(sequence):
        await agent.handle_session_notice(MessageRecallEvent(time=1, self_id=99, data={
            "message_scene": "group", "peer_id": 20, "sender_id": 10, "message_seq": sequence,
            "operator_id": 10, "display_suffix": "",
        }))

    key = QqSessionKey(99, 20, 10)
    first = await _user(database, 800, "first")
    await database.qq_sessions.enqueue(key, first)
    await database.qq_sessions.start(key, first, 1_000, {"message_id": "800", "content": "first"}, limit=10)
    await database.qq_sessions.silent(first)
    await _user(database, 801, "撤回前补充")
    second = await _user(database, 802, "second")
    await database.qq_sessions.enqueue(key, second)
    await database.qq_sessions.start(key, second, 1_000, {"message_id": "802", "quote": {"message_id": "801"}}, limit=10)
    await database.qq_sessions.silent(second)
    await recall(801)
    await recall(803)
    late = await _user(database, 803, "撤回先到")
    assert not await database.qq_lifecycle.permits(99, 20, 10, late, 803)
    assert await database.select_by_msg_id(msg_id=801, group_id=20) is None
    assert await database.search_messages(group_id=20, user_id=None, content_query="撤回前补充") == []
    assert await load_message_context(object(), MessageSource("99", "group", 20), 801, database) == (None, [])
    third = await _user(database, 804, "third")
    await database.qq_sessions.enqueue(key, third)
    context = await database.qq_sessions.start(key, third, 1_000, {"message_id": "804"}, limit=10)
    assert context.own_messages == []
    previous = json.loads(context.history[-1].content)
    assert previous["own_messages"] == [] and "quote" not in previous["trigger"]


@pytest.mark.asyncio
async def test_rejoin_preserves_prior_turns_but_advances_group_background_boundary(agent, database):
    from nonebot.adapters.milky.event import GroupMemberDecreaseEvent, GroupMemberIncreaseEvent

    key = QqSessionKey(99, 20, 10)
    first = await _user(database, 900, "first")
    await database.qq_sessions.enqueue(key, first)
    await database.qq_sessions.start(key, first, 1_000, {"message_id": "900"}, limit=10)
    await database.qq_sessions.silent(first)
    await agent.handle_session_notice(GroupMemberDecreaseEvent(time=2, self_id=99, data={"group_id": 20, "user_id": 10}))
    await _user(database, 901, "during absence", user=20)
    pending = await _user(database, 902, "delayed trigger")
    assert not await database.qq_lifecycle.permits(99, 20, 10, pending, 902)
    await agent.handle_session_notice(GroupMemberIncreaseEvent(time=3, self_id=99, data={"group_id": 20, "user_id": 10}))
    await agent.handle_session_notice(GroupMemberDecreaseEvent(time=2, self_id=99, data={"group_id": 20, "user_id": 10}))
    assert not await database.qq_lifecycle.permits(99, 20, 10, pending, 902)
    await _user(database, 903, "after rejoin", user=20)
    second = await _user(database, 904, "second")
    assert await database.qq_lifecycle.permits(99, 20, 10, second, 904)
    await database.qq_sessions.enqueue(key, second)
    context = await database.qq_sessions.start(key, second, 1_000, {"message_id": "904"}, limit=10)
    assert context.history
    assert [item["content"] for item in context.group_background] == ["after rejoin"]


@pytest.mark.asyncio
async def test_raw_ingress_is_recoverable_only_until_turn_enqueued(database):
    key = QqSessionKey(99, 20, 10)

    async def observe():
        return await database.insert(1_000, 910, 10, 20, "Alice", "user", "trigger", bot_user_id=99, track_qq_ingress=True)

    initial = await observe()
    await MessageDatabase().qq_sessions.interrupt()
    retried = await observe()
    assert not retried.inserted and retried.resume_ingress and retried.message_id == initial.message_id
    assert await database.qq_sessions.enqueue(key, initial.message_id)
    assert not (await observe()).resume_ingress


@pytest.mark.asyncio
async def test_cancel_only_stops_request_owned_by_command_sender(agent, database, monkeypatch):
    from nonebot.exception import FinishedException

    from plugins.agent.session_admission import QQ_REQUEST_CANCELLED, reserve

    key = QqSessionKey(99, 20, 10)
    ready = asyncio.Event()
    replies = []

    async def finish(text):
        replies.append(text)
        raise FinishedException

    async def wait_for_work():
        entry = reserve(key, 150)
        ready.set()
        try:
            await asyncio.Future()
        finally:
            entry.release()

    monkeypatch.setattr(agent.common, "finish", finish)
    monkeypatch.setattr(agent, "sender_names_from_milky_message", lambda _message: ("user", None, None))

    async def send_cancel(user_id, command_sequence):
        event = SimpleNamespace(
            self_id="99", get_user_id=lambda: str(user_id),
            data=SimpleNamespace(message_seq=command_sequence, group=SimpleNamespace(group_id=20), segments=[
                {"type": "reply", "data": {"message_seq": 150}},
                {"type": "mention", "data": {"user_id": 10}},
                {"type": "text", "data": {"text": " /cancel"}},
            ]),
        )
        await agent.handle_common(SimpleNamespace(self_id="99"), event)

    task = asyncio.create_task(wait_for_work())
    await ready.wait()
    try:
        with pytest.raises(FinishedException):
            await send_cancel(11, 151)
        assert not task.done()
        with pytest.raises(FinishedException):
            await send_cancel(10, 152)
        with pytest.raises(asyncio.CancelledError) as failure:
            await task
        assert failure.value.args == (QQ_REQUEST_CANCELLED,)
        row = await _user(database, 150, "cancelled trigger")
        assert not await database.qq_lifecycle.permits(99, 20, 10, row, 150)
        assert replies == ["这条消息没有可取消的本人请求。", "已请求停止处理这条消息。"]
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_membership_notice_suppresses_running_group_reply(agent, database, monkeypatch):
    from nonebot.adapters.milky.event import GroupMemberDecreaseEvent

    key = QqSessionKey(99, 20, 10)
    trigger = await _user(database, 250, "trigger")
    started = asyncio.Event()
    release = asyncio.Event()

    async def chat(*_args, **_kwargs):
        started.set()
        await release.wait()
        return {"response": {"messages": [TurnMessage(role="assistant", content="reply")]}}

    send = AsyncMock()
    monkeypatch.setattr(agent, "chat_engine", SimpleNamespace(chat_agent=chat))
    monkeypatch.setattr(agent, "send_messages", send)
    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        turn = tasks.create_task(_run(agent, key, trigger, 250, "trigger"))
        await started.wait()
        await agent.handle_session_notice(GroupMemberDecreaseEvent(time=2, self_id=99, data={"group_id": 20, "user_id": 10}))
        release.set()

    assert not turn.result()
    assert _turn_row(database, trigger).status == "failed"
    send.assert_not_awaited()


def test_admission_caps_person_and_group():
    from plugins.agent.session_admission import MAX_PENDING_PER_GROUP, MAX_PENDING_PER_USER, reserve

    entries = []
    try:
        key = QqSessionKey(99, 20, 10)
        entries.extend(reserve(key) for _ in range(MAX_PENDING_PER_USER))
        assert all(entry is not None for entry in entries)
        assert reserve(key) is None
        entries.extend(reserve(QqSessionKey(99, 20, user)) for user in range(100, 100 + MAX_PENDING_PER_GROUP - len(entries)))
        assert all(entry is not None for entry in entries)
        assert reserve(QqSessionKey(99, 20, 50)) is None
        entries.append(reserve(QqSessionKey(99, 21, 10)))
        assert entries[-1] is not None
    finally:
        for entry in entries:
            if entry is not None:
                entry.release()


def _incoming_followup():
    return SimpleNamespace(
        self_id="99", get_user_id=lambda: "10", is_tome=lambda: True,
        data=SimpleNamespace(
            message_seq=102, sender_id=10, group=SimpleNamespace(group_id=20),
            segments=[{"type": "text", "data": {"text": "分析刚才的图片"}}],
        ),
    )


async def test_mismatched_bot_does_not_start_qq_ingress(agent, monkeypatch):
    ingress = AsyncMock()
    monkeypatch.setattr(agent, "_handle_common", ingress)
    await agent.handle_common(SimpleNamespace(self_id="88"), _incoming_followup())
    ingress.assert_not_awaited()


@pytest.mark.parametrize("withdraw", [True, False])
async def test_queued_recent_media_uses_event_bot_and_rechecks_source(agent, database, monkeypatch, withdraw):
    import nonebot

    from plugins.agent.session_admission import QqAdmission, reserve

    bots = {key: SimpleNamespace(self_id=key, send_group_message_reaction=AsyncMock()) for key in ("88", "99")}
    monkeypatch.setattr(nonebot, "get_bots", lambda: bots)
    hydrate = AsyncMock(return_value=([b"photo"], [], 101))
    chat = AsyncMock(return_value={"response": {"messages": [TurnMessage(role="assistant", content="ok")]}})
    monkeypatch.setattr(agent, "hydrate_recent_media_context", hydrate)
    monkeypatch.setattr(agent, "chat_engine", SimpleNamespace(chat_agent=chat))
    monkeypatch.setattr(agent, "message_gateway", AsyncMock(return_value=True))
    monkeypatch.setattr(agent, "send_messages", AsyncMock(return_value=DeliveryResult(attempted=1, sent=1)))
    await _user(database, 101, "[图片]")
    ahead = reserve(QqSessionKey(99, 20, 10))
    waiting = asyncio.Event()
    wait = QqAdmission.wait

    async def notify(entry):
        waiting.set()
        await wait(entry)

    monkeypatch.setattr(QqAdmission, "wait", notify)
    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        tasks.create_task(agent.handle_common(bots["99"], _incoming_followup()))
        try:
            await waiting.wait()
            assert hydrate.await_args.args[0] is bots["99"]
            if withdraw:
                # Simulate a recall persisted by another worker, without an in-process notice.
                await database.qq_lifecycle.recall(99, 20, 101)
        finally:
            ahead.release()
    if withdraw:
        chat.assert_not_awaited()
    else:
        assert chat.await_args.kwargs["image_inputs"] == [b"photo"]
    bots["88"].send_group_message_reaction.assert_not_awaited()


@pytest.mark.parametrize("committed", [False, True])
async def test_cancel_during_file_index_only_cleans_unindexed_files(agent, database, monkeypatch, tmp_path, committed):
    from plugins.agent.attachments import stage_message_bytes

    files = []
    blocked = asyncio.Event()
    insert = database.insert_attachment

    async def stage(*args, **kwargs):
        files.extend([
            await stage_message_bytes(
                b"test", name, memory_dir=tmp_path, workspace_key="group-20",
                message_time=kwargs["message_time"], message_id=kwargs["message_id"],
            )
            for name in ("a.txt", "b.txt", "c.txt")
        ])
        return files

    async def index(**kwargs):
        if kwargs["file_name"] == "b.txt":
            if committed:
                await insert(**kwargs)
            blocked.set()
            await asyncio.Future()
        return await insert(**kwargs)

    monkeypatch.setattr(agent, "message_gateway", AsyncMock(return_value=True))
    monkeypatch.setattr(agent, "stage_message_files", stage)
    monkeypatch.setattr(database, "insert_attachment", index)
    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        request = tasks.create_task(agent.handle_common(SimpleNamespace(self_id="99"), _incoming_followup()))
        await blocked.wait()
        request.cancel()
    assert request.cancelled()
    assert [file.local_path.exists() for file in files] == [True, committed, False]


async def test_cancel_waits_for_inflight_sqlite_commit_before_removing_file(database, tmp_path):
    from plugins.agent.attachments import PendingAttachments, stage_message_bytes

    message_id = await _user(database, 101, "file")
    item = await stage_message_bytes(
        b"test", "document.txt", memory_dir=tmp_path, workspace_key="group-20",
        message_time=1000, message_id=message_id,
    )
    committing, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()

    @event.listens_for(database.engine, "commit", once=True)
    def delay_commit(connection):
        loop.call_soon_threadsafe(committing.set)
        assert release.wait(5)

    async def index():
        with closing(PendingAttachments([item])) as pending:
            await pending.index(
                database, item, msg_time=1000, message_id=message_id, msg_id=101,
                user_id=10, group_id=20, kind="file", expires_at=9_999_999_999_999,
            )

    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        request = tasks.create_task(index())
        try:
            await committing.wait()
            request.cancel()
            await asyncio.sleep(0)
            assert not request.done()
        finally:
            release.set()
    assert request.cancelled()
    indexed = await database.select_attachments_by_msg_time(1000, message_id=message_id)
    assert [row.physical_path for row in indexed] == [str(item.local_path)]
    assert item.local_path.read_bytes() == b"test"


@pytest.mark.asyncio
async def test_private_atlas_receives_only_approved_native_history(agent, database, monkeypatch, tmp_path):
    from pydantic_ai import Agent, Conversation

    from plugins.agent import private_conversation
    from test.integration.scripted_model import answer, scripted_model
    from utils.agents import cognitive
    from utils.agents.neutral_core import HyperBotCore

    seen, sessions = [], []
    model = scripted_model(
        observe=lambda _, parts: seen.append(str(parts)),
        responses=[answer("已确认"), answer("继续完成"), answer("其他用户")],
    )
    original = Agent.run

    async def track(self, *args, **kwargs):
        if kwargs.get("conversation") is not None:
            sessions.append(kwargs["conversation"])
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(Agent, "run", track)
    monkeypatch.setattr(agent, "HyperBotCore", HyperBotCore)
    monkeypatch.setattr(agent, "chat_engine", cognitive.ChatEngine())
    monkeypatch.setattr(cognitive, "create_agent_model", lambda **_: model)
    monkeypatch.setattr(cognitive, "native_web_search_support", lambda *_: (False, "offline"))
    sent = []

    async def send(_group, _reply, response):
        sent.append(agent.outgoing_message_content(response["messages"][-1]))
        return DeliveryResult(attempted=1, sent=1, message_ids=(5000 + len(sent),))

    async def decide(_self, _prompt, _content, schema, **_kwargs):
        return schema(passed=True) if schema is private_conversation.Review else schema(signals=[])

    monkeypatch.setattr(agent, "send_messages", send)
    monkeypatch.setattr(private_conversation.DecisionLLM, "structured", decide)
    for seq, (user, text) in enumerate([(7, "第一条"), (7, "第二条"), (8, "第三条")], start=800):
        message_id = await _user(database, seq, text, user=user, group=None)
        assert await _run(agent, QqSessionKey(99, None, user), message_id, seq, text)
        assert _turn_row(database, message_id).status == "settled"
    assert sent == ["已确认", "继续完成", "其他用户"]
    assert len(sessions) == 3 and all(isinstance(c, Conversation) for c in sessions)
    assert sessions[0].conversation_id == sessions[1].conversation_id != sessions[2].conversation_id
    assert [len(c.messages) for c in sessions] == [0, 2, 0]
    assert seen[1].count("已确认") == 1 and seen[1].count("第一条") == 1
    assert "已确认" not in seen[2] and "第一条" not in seen[2]
    assert not list(tmp_path.rglob("conversations.sqlite"))


@pytest.mark.parametrize("damage", ['{"trigger":', "null", '{"trigger":{},"own_messages":[null]}',
                                    '{"trigger":{"quote":1},"own_messages":[]}'])
async def test_private_history_recovers_past_broken_snapshot(database, damage, caplog):
    key = QqSessionKey(99, None, 10)
    store = database.qq_sessions

    async def start(seq, text):
        row = await _user(database, seq, text, group=None)
        assert await store.enqueue(key, row)
        context = await store.start(key, row, 2000, {"message_id": str(seq), "content": text}, limit=10)
        return row, context

    async def settle(row, seq, text):
        await store.begin_delivery(row)
        await database.insert(2100, seq, 10, None, "bot", "assistant", text, bot_user_id=99, session_trigger_id=row)

    first, _ = await start(1, "valid")
    await settle(first, 2, "keep")
    broken, _ = await start(3, "private-original")
    await settle(broken, 4, "orphan")
    with Session(database.engine) as session:
        session.get_one(QqSessionTurn, broken).input_json = damage
        session.commit()
    later, ctx = await start(5, "next")
    assert [m.role for m in ctx.history] == ["user", "assistant"]
    assert ctx.history[-1].content == "keep" and not ctx.own_messages
    assert _turn_row(database, later).previous_trigger_id == broken
    assert _turn_row(database, broken).input_json == damage
    await settle(later, 6, "recovered")
    _, ctx = await start(7, "again")
    assert [m.content for m in ctx.history if m.role == "assistant"] == ["keep", "recovered"]
    assert "private-original" not in caplog.text and "orphan" not in caplog.text


@pytest.mark.parametrize("started", [True, False])
async def test_interrupted_private_turn_is_not_replayed_after_restart(database, started):
    key = QqSessionKey(99, None, 10)
    previous = await _user(database, 10, "valid", group=None)
    await database.qq_sessions.enqueue(key, previous)
    await database.qq_sessions.start(key, previous, 900, {"content": "valid"}, limit=1)
    await database.qq_sessions.begin_delivery(previous)
    await database.insert(950, 11, 10, None, "bot", "assistant", "confirmed", bot_user_id=99, session_trigger_id=previous)
    row = await _user(database, 1, "interrupted", group=None)
    await database.qq_sessions.enqueue(key, row)
    if started:
        await database.qq_sessions.start(key, row, 1000, {"content": "interrupted"}, limit=10)
    database.engine.dispose()
    store = MessageDatabase().qq_sessions
    await store.interrupt()
    current = await _user(database, 2, "new", group=None)
    await store.enqueue(key, current)
    ctx = await store.start(key, current, 2000, {"content": "new"}, limit=1)
    assert [m.role for m in ctx.history] == ["user", "assistant"]
    assert ctx.history[-1].content == "confirmed" and not ctx.own_messages
    assert _turn_row(database, current).previous_trigger_id == row
    assert _turn_row(database, row).status == "failed"


async def test_private_recovery_delivers_new_turn_once_without_retrying_failed_input(agent, database, monkeypatch):
    key = QqSessionKey(99, None, 10)
    calls = []

    async def chat(messages, **kwargs):
        calls.append(kwargs["user_text"])
        assert "bad-input" not in str(messages)
        return {"response": {"messages": [TurnMessage(role="assistant", content="ok")]}}

    send = AsyncMock(return_value=DeliveryResult(attempted=1, sent=1, message_ids=(88,)))
    monkeypatch.setattr(agent, "chat_engine", SimpleNamespace(chat_agent=chat))
    monkeypatch.setattr(agent, "send_messages", send)
    previous = await _user(database, 41, "bad-input", group=None)
    await database.qq_sessions.enqueue(key, previous)
    await database.qq_sessions.start(key, previous, 1000, {"content": "bad-input"}, limit=10)
    await database.qq_sessions.interrupt()
    current = await _user(database, 42, "hello", group=None)
    assert await _run(agent, key, current, 42, "hello")
    assert calls == ["hello"]
    send.assert_awaited_once()
    assert _turn_row(database, current).status == "settled"
