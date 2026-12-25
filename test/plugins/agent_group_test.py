"""QQ group ingress, scoped tools, withdrawal and public replies."""
# ruff: noqa: S101

from contextlib import AsyncExitStack
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest

from utils.agent_protocol import AgentResponse
from utils.agents.group_turn import group_run
from utils.agents.private_turn import private_run
from utils.delivery import DeliveryResult

pytestmark = pytest.mark.asyncio


@pytest.fixture
def room_base(monkeypatch):
    import nonebot

    monkeypatch.setattr(nonebot, "require", lambda *_args, **_kwargs: None)
    from plugins.agent import gateway, group_channel, handlers

    monkeypatch.setattr(gateway, "_get_wake_words", lambda _: [])
    monkeypatch.setattr(gateway.EnvConfig, "AGENT_AUTO_REPLY_WHITELIST_MODE", False)
    monkeypatch.setattr(gateway.EnvConfig, "AGENT_AUTO_REPLY_BLACKLIST_GROUP_LIST", [])
    monkeypatch.setattr(gateway.EnvConfig, "AGENT_WHITELIST_MODE", False)
    monkeypatch.setattr(gateway.EnvConfig, "AGENT_BLACKLIST_PERSON_LIST", [])
    monkeypatch.setattr(gateway.EnvConfig, "AGENT_BLACKLIST_GROUP_LIST", [])
    data = SimpleNamespace(calls=[], sent=[], seq=0, opportunity=False)

    class Core:
        async def run(self, request, *, tools, progress_reporter=None):
            assert progress_reporter is None
            scope = group_run.get()
            assert scope is not None and private_run.get() is None
            data.calls.append(scope)
            return AgentResponse(text="group-result")

    async def send(_group, _reply, body):
        data.sent.append(handlers.outgoing_message_content(body["messages"][-1]))
        return DeliveryResult(attempted=1, sent=1, message_ids=(1000 + len(data.sent),))

    async def decide(*args):
        return data.opportunity

    monkeypatch.setattr(handlers, "send_messages", send)
    monkeypatch.setattr(gateway, "_reply_check_should_reply", decide)
    monkeypatch.setattr(handlers, "HyperBotCore", lambda _: Core())
    monkeypatch.setattr(handlers.storage, "messages_db", SimpleNamespace(insert=AsyncMock()))

    async def run(text, *, addressed=True):
        group, user = 100, "7"
        data.seq += 1
        event = SimpleNamespace(
            self_id="42",
            is_tome=lambda: addressed,
            to_me=addressed,
            get_user_id=lambda: user,
            get_plaintext=lambda: text,
            data=SimpleNamespace(
                group=SimpleNamespace(group_id=group),
                group_member=SimpleNamespace(role="member"),
                segments=[{"type": "text", "data": {"text": text}}],
            ),
        )
        incoming = cast(gateway.MessageEvent, event)
        ch = group_channel.GroupChannel(incoming, group, user, data.seq, None)
        try:
            with group_channel.ingress.set(ch):
                if not await gateway.message_gateway(incoming, AsyncMock(return_value=[])):
                    return False
            context = handlers.AgentRequestContext(
                event=incoming,
                user_id=user,
                user_name=user,
                group_id=group,
                msg_time=1000,
                event_id=int(ch.seq),
                text=text,
                images=[],
                quoted_images=[],
                videos=[],
                group_channel=ch,
            )
            ch.attach(context.admission)
            result = await handlers._process_queued_agent_request(context, [], bot=None)
            assert group_run.get() is None and private_run.get() is None
            return result
        finally:
            await ch.close()

    data.run = run
    return data


async def test_group_gateway_and_scope(room_base):
    room = room_base
    assert not await room.run("别回复")
    assert not await room.run("群里的普通闲聊", addressed=False)
    assert not room.calls
    await room.run("请帮我做份报告")
    assert room.sent == ["group-result"]
    scope = room.calls[-1]
    assert scope.addressed and scope.permits_call({"group_id": 100})
    assert not scope.permits_call({"group_id": 101})
    assert not scope.permits_call({"message_scene": "friend"})
    assert not scope.allow_business("set_group_name", False)
    assert not scope.allow_business("get_cookies", False)
    room.opportunity = True
    await room.run("谁能帮我调研价格", addressed=False)
    assert len(room.calls) == 2 and room.sent[-1] == "group-result"
    assert not room.calls[-1].addressed


async def test_retired_group_commands_do_not_start_a_turn(room_base):
    await room_base.run("/群助手 执行 目标")
    assert not room_base.calls and "下线" in room_base.sent[-1]


async def test_group_wake_word_is_addressed_even_without_milky_mention(room_base, monkeypatch):
    from plugins.agent import gateway

    monkeypatch.setattr(gateway, "_get_wake_words", lambda _: ["小助手"])
    await room_base.run("小助手 请查询本周天气", addressed=False)
    assert room_base.calls[-1].addressed


async def test_group_withdrawal_invalidates_a_queued_reference():
    from plugins.agent.group_channel import GroupChannel, withdraw

    event = SimpleNamespace(self_id="42", data=SimpleNamespace(segments=[]))
    ch = GroupChannel(event, 100, "7", 3, 2)
    run = AsyncMock()
    try:
        assert await ch.route(addressed=True)
        await withdraw(42, 101, message_id="2")
        assert not ch.withdrawn
        await withdraw(42, 100, message_id="2")
        assert not await ch.run_queued(run)
        run.assert_not_awaited()
    finally:
        await ch.close()


async def test_member_departure_and_disband_only_affect_matching_bot_and_group(monkeypatch):
    from plugins.agent import group_channel

    clear = AsyncMock()
    monkeypatch.setattr(group_channel, "clear_group_memory", clear)
    channels = [
        group_channel.GroupChannel(SimpleNamespace(self_id=bot, data=SimpleNamespace(segments=[])), 100, actor, 5, None)
        for bot, actor in [("42", "7"), ("42", "8"), ("43", "7")]
    ]
    try:
        await group_channel.withdraw(42, 100, actor="7")
        assert [ch.withdrawn for ch in channels] == [True, False, False]
        clear.assert_not_awaited()
        await group_channel.withdraw(42, 100, disband=True)
        assert [ch.withdrawn for ch in channels] == [True, True, False]
        clear.assert_awaited_once_with(42, 100)
    finally:
        for ch in channels:
            await ch.close()


@pytest.mark.parametrize(("mode", "limit"), [
    ("private", None), ("mention", None), ("blacklist", None), ("active", None),
    ("cooldown", None), ("proactive", 4), ("short", 2), ("no_trigger", 20),
])
async def test_gate_only_loads_history_for_proactive_decision_or_missing_trigger(monkeypatch, mode, limit):
    from nonebot.exception import FinishedException

    from plugins.agent import gateway, handlers
    from utils.database.qq_sessions import QqSessionKey

    group = None if mode == "private" else 111
    direct = mode in {"private", "mention", "blacklist", "no_trigger"}
    event = SimpleNamespace(
        self_id="42", is_tome=lambda: direct, to_me=direct, get_user_id=lambda: "7",
        get_plaintext=lambda: "请问明天天气如何",
        data=SimpleNamespace(group=SimpleNamespace(group_id=group) if group else None, segments=[]),
    )
    ctx = handlers.AgentRequestContext(
        event=event, user_id="7", user_name="Bob", group_id=group, msg_time=1000,
        event_id=8, text=event.get_plaintext(), images=[], quoted_images=[], videos=[],
        message_id=None if mode == "no_trigger" else 81,
    )
    history = [{"role": "user", "content": "old"}]
    db = SimpleNamespace(
        prepare_message=AsyncMock(return_value=history),
        qq_sessions=SimpleNamespace(enqueue=AsyncMock(return_value=True), interrupt=AsyncMock()),
    )
    monkeypatch.setattr(handlers.storage, "messages_db", db)
    monkeypatch.setattr(gateway, "_get_wake_words", lambda _: [])
    monkeypatch.setattr(gateway, "_reply_check_next_at", {group: float("inf")} if mode == "cooldown" else {})
    monkeypatch.setattr(gateway, "_reply_check_group_is_active", AsyncMock(return_value=mode == "active"))
    score = AsyncMock(return_value=SimpleNamespace(should_reply=True))
    monkeypatch.setattr(gateway, "score_reply_gate", score)
    monkeypatch.setattr(gateway, "LLMDecisionProvider", lambda: None)
    monkeypatch.setattr(handlers.EnvConfig, "QUERY_MESSAGE_NUMBERS", 2 if mode == "short" else 20)
    for key, value in {
        "AGENT_WHITELIST_MODE": False, "AGENT_BLACKLIST_PERSON_LIST": [],
        "AGENT_BLACKLIST_GROUP_LIST": [111] if mode == "blacklist" else [],
        "AGENT_AUTO_REPLY_WHITELIST_MODE": False, "AGENT_AUTO_REPLY_BLACKLIST_GROUP_LIST": [],
    }.items():
        monkeypatch.setattr(gateway.EnvConfig, key, value)
    async with AsyncExitStack() as stack:
        gate = handlers._gate_incoming(db, ctx, QqSessionKey(42, group, 7), stack)
        if mode in {"blacklist", "active", "cooldown"}:
            with pytest.raises(FinishedException):
                await gate
            db.qq_sessions.enqueue.assert_not_awaited()
        else:
            assert await gate == (history if mode == "no_trigger" else [])
    if limit is None:
        db.prepare_message.assert_not_awaited()
    else:
        db.prepare_message.assert_awaited_once_with(7, group, query_numbers=limit, before_time=1000, bot_user_id=42)
    assert score.await_count == int(mode in {"proactive", "short"})
