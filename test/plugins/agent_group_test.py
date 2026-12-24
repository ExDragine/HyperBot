"""QQ group ingress, SDK partitions, collaboration, grants and public receipts."""
# ruff: noqa: S101

import asyncio
import re
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest
from hyperbot.supervisor.models import Review

from utils.agent_protocol import AgentResponse
from utils.agents.group_turn import group_run
from utils.agents.private_turn import private_run
from utils.delivery import DeliveryResult

pytestmark = pytest.mark.asyncio


@pytest.fixture
def room(monkeypatch, tmp_path):
    import nonebot

    monkeypatch.setattr(nonebot, "require", lambda *_args, **_kwargs: None)
    from plugins.agent import gateway, group_channel, group_tasks, handlers

    monkeypatch.setattr(group_channel, "DIRECTORY", tmp_path / "agent")
    monkeypatch.setattr(gateway, "_get_wake_words", lambda _: [])
    monkeypatch.setattr(gateway.EnvConfig, "AGENT_AUTO_REPLY_WHITELIST_MODE", False)
    monkeypatch.setattr(gateway.EnvConfig, "AGENT_AUTO_REPLY_BLACKLIST_GROUP_LIST", [])
    monkeypatch.setattr(gateway.EnvConfig, "AGENT_WHITELIST_MODE", False)
    monkeypatch.setattr(gateway.EnvConfig, "AGENT_BLACKLIST_PERSON_LIST", [])
    monkeypatch.setattr(gateway.EnvConfig, "AGENT_BLACKLIST_GROUP_LIST", [])
    data = SimpleNamespace(calls=[], sent=[], seq=0, review=True, hook=None, success=True, opportunity=False)

    class Core:
        async def run(self, request, *, tools):
            scope = group_run.get()
            assert scope is not None and private_run.get() is None
            data.calls.append(scope)
            if data.hook:
                await data.hook(scope)
            return AgentResponse(text="group-result")

    async def send(_group, _reply, body):
        data.sent.append(handlers.outgoing_message_content(body["messages"][-1]))
        return DeliveryResult(
            attempted=1, sent=int(data.success), message_ids=(1000 + len(data.sent),) if data.success else ()
        )

    async def decide(*args):
        return data.opportunity

    async def review(packet):
        return Review(passed=data.review)

    monkeypatch.setattr(group_tasks, "review", review)
    monkeypatch.setattr(handlers, "send_messages", send)
    monkeypatch.setattr(gateway, "_reply_check_should_reply", decide)
    monkeypatch.setattr(handlers, "HyperBotCore", lambda _: Core())
    data.db = SimpleNamespace(insert=AsyncMock(return_value=None))
    monkeypatch.setattr(handlers.storage, "messages_db", data.db)

    async def run(text, *, user="7", bot="42", group=100, role="member", addressed=True, reply=None, segments=None):
        data.seq += 1
        event = SimpleNamespace(
            self_id=bot,
            is_tome=lambda: addressed,
            to_me=addressed,
            get_user_id=lambda: user,
            get_plaintext=lambda: text,
            data=SimpleNamespace(
                group=SimpleNamespace(group_id=group),
                group_member=SimpleNamespace(role=role),
                segments=segments or [{"type": "text", "data": {"text": text}}],
            ),
        )
        incoming = cast(gateway.MessageEvent, event)
        ch = group_channel.GroupChannel(incoming, group, user, data.seq, reply, role)
        try:
            with group_channel.ingress.set(ch):
                if not await gateway.message_gateway(incoming, []):
                    return False
            context = handlers.AgentRequestContext(
                event=incoming,
                user_id=user,
                user_name=user,
                group_id=group,
                msg_time=1000,
                event_id=int(ch.seq),
                reply_seq=reply,
                text=text,
                images=[],
                quoted_images=[],
                videos=[],
                group_channel=ch,
            )
            ch.forward(context)
            result = await handlers._process_queued_agent_request(context, [], bot=None)
            assert group_run.get() is None and private_run.get() is None
            return result
        finally:
            await ch.close()

    async def state():
        account = group_channel.GroupAccount("42", 100, "7")
        async with account.store:
            return await account.agent.state(account.access)

    data.run = run
    data.state = state
    return data


async def test_profile_member_memory_gate_and_receipts(room, monkeypatch):
    from plugins.agent import gateway, group_channel

    await room.run("/群助手 记住 决策 版本 周五发布")
    assert "没有权限" in room.sent[-1]
    await room.run("/群助手 记住 决策 版本 周五发布", role="admin", addressed=False)
    await room.run("/群助手 记住 成员 我做测试", user="8")
    await room.run("/群助手 模式 点名", role="owner")
    room.opportunity = True
    await room.run("怎么测试", addressed=False)
    assert not room.calls
    await room.run("什么时候发版")
    assert room.calls[-1].permits("memory")
    assert room.calls[-1].memory_store.__self__.access == group_channel.identity("42", 100, "7")
    assert "周五发布" in str(room.calls[-1].capability.context)
    assert "我做测试" in str(room.calls[-1].capability.context)
    await room.run("为什么", user="9", addressed=False, reply=1005)
    assert room.calls[-1].capability.context["topic"] == room.calls[-2].capability.context["topic"]
    await room.run("另一件事")
    assert "什么时候发版" not in str(room.calls[-1].capability.context)
    await room.run("什么时候发版", bot="43")
    await room.run("什么时候发版", group=101)
    assert all("周五发布" not in str(x.capability.context) for x in room.calls[-2:])
    await group_channel.withdraw("42", 100, message_id="2")
    assert [m.key for m in (await room.state()).memory] == ["8"]
    await group_channel.withdraw("42", 100, actor="8")
    assert not (await room.state()).memory
    monkeypatch.setattr(gateway.EnvConfig, "AGENT_BLACKLIST_PERSON_LIST", [7])
    await room.run("/群助手 模式 常驻", role="admin")
    assert (await room.state()).profile.mode == "mention_only"


async def test_group_approval_is_owner_only_and_review_blocks(room):
    async def pause(scope):
        if scope.harness and not scope.harness.task.answers:
            scope.harness.request_approval("对比两种方案")

    room.hook = pause
    await room.run("/群助手 规划 周五发布")
    assert "/群助手 回答" in room.sent[-1], room.sent
    match = re.search(r"[0-9a-f]{16}", room.sent[-1])
    assert match is not None
    key = match[0]
    await room.run(f"/群助手 回答 {key} 批准", role="admin", user="8")
    assert "没有权限" in room.sent[-1]
    assert (await room.state()).topics[0].status == "waiting"
    await room.run(f"/群助手 回答 {key} 批准", segments=[{"type": "forward", "data": {}}])
    assert (await room.state()).topics[0].status == "waiting"
    await room.run(f"/群助手 回答 {key} 批准")
    assert room.sent[-1] == "group-result", room.sent
    assert (await room.state()).topics[0].status == "completed"
    room.hook = None
    room.review = False
    await room.run("/群助手 执行 第二个任务")
    assert "未通过核验" in room.sent[-1]


async def test_live_addition_consumed_once_and_recall_invalidates_topic(room):
    from plugins.agent import group_channel

    ready = asyncio.Event()
    received = []

    async def hook(scope):
        if scope.harness:
            ready.set()
            async with asyncio.timeout(4):
                while not received:
                    received.extend(scope.capability.updates())
                    await asyncio.sleep(0.01)

    room.hook = hook
    work = asyncio.create_task(room.run("/群助手 执行 比较平台"))
    await asyncio.wait_for(ready.wait(), 4)
    await room.run("加上 Linux", addressed=False, user="8", reply=1)
    await work
    assert received == [{"actor": "8", "id": "2", "text": "加上 Linux"}]
    assert len(room.calls) == 1 and room.sent == ["group-result"]
    await group_channel.withdraw(42, 100, message_id="2")
    assert not (await room.state()).topics


async def test_offer_mute_and_failed_send_do_not_create_false_replies(room):
    room.opportunity = True
    await room.run("谁能帮忙调研新款电脑", addressed=False)
    assert not room.calls and "需要我" in room.sent[-1]
    await room.run("可以", user="8", addressed=False, reply=1001)
    assert room.calls[-1].harness.task.objective == "谁能帮忙调研新款电脑"
    topic = (await room.state()).topics[0]
    await room.run(f"/群助手 静音 {topic.id}")
    await room.run("继续", reply=1002)
    assert len(room.calls) == 1
    await room.run(f"/群助手 恢复 {topic.id}")
    room.success = False
    await room.run("继续", reply=1002)
    assert len(room.calls) == 2 and not (await room.state()).topics[0].entries[-1].answer


async def test_background_persisted_reviewed_and_member_checked(room, monkeypatch):
    from plugins.agent import group_worker
    from test.integration.scripted_model import answer, scripted_model

    sent = []

    async def post(**kw):
        sent.append(kw)
        return SimpleNamespace(message_seq=300)

    member = AsyncMock(return_value=SimpleNamespace(user_id=7))
    bot = SimpleNamespace(self_id="42", get_group_member_info=member, send_group_message=post)
    monkeypatch.setattr(group_worker, "get_bot", lambda _: bot)
    monkeypatch.setattr(
        group_worker,
        "create_agent_model",
        lambda **_: scripted_model(observe=lambda *_: None, responses=[answer("公开结果")]),
    )
    await room.run("/群助手 后台 汇总周报")
    assert not room.calls and "已安排" in room.sent[-1]
    await group_worker.poll_groups(room.db)
    await group_worker.poll_groups(room.db)
    assert len(sent) == 1 and sent[0]["group_id"] == 100 and "公开结果" in sent[0]["message"], await room.state()
    assert member.await_count >= 2
    await room.run("/群助手 后台 重算")
    member.return_value = None
    await group_worker.poll_groups(room.db)
    assert len(sent) == 1


async def test_group_web_phrases_never_trigger_fallback_or_grant_access(room, monkeypatch):
    from plugins.agent import private_sources
    from utils.providers.deepseek import web

    read, search = AsyncMock(), AsyncMock()
    monkeypatch.setattr(private_sources, "read_public", read)
    monkeypatch.setattr(web, "search_web", search)
    await room.run("/群助手 执行 联网核实项目发布日期")
    assert room.sent[-1] == "group-result"
    await room.run("/群助手 工具 无", role="owner")
    await room.run("/群助手 执行 请联网核实 https://example.org/report")
    assert room.sent[-1] == "group-result" and not room.calls[-1].permits("web")
    read.assert_not_awaited()
    search.assert_not_awaited()


async def test_group_review_uses_actual_receipts_independent_of_keywords(room, monkeypatch):
    from plugins.agent import group_tasks

    review = AsyncMock(return_value=Review(passed=True))
    monkeypatch.setattr(group_tasks, "review", review)

    async def look_back(scope):
        scope.record_read("search_messages", True, "群里猜测周五发布")

    room.hook = look_back
    await room.run("/群助手 执行 联网核实项目发布日期")
    assert review.await_args_list[-1].args[0]["facts"]["turn"]["summary"] == "search_messages 群里猜测周五发布"

    async def with_sources(scope):
        scope.record_read("fetch_page", True, "官网确认周四发布")

    room.hook = with_sources
    await room.run("/群助手 执行 项目发布日期是什么时候")
    assert room.sent[-1] == "group-result"
    assert review.await_args_list[-1].args[0]["facts"]["turn"]["summary"] == "fetch_page 官网确认周四发布"


async def test_revoke_member_cannot_stop_another_members_live_task(room):
    from plugins.agent import group_channel

    active = group_channel.GroupChannel(SimpleNamespace(self_id="42"), 100, "7", 1, None, None)
    admission = SimpleNamespace(cancelled=False)

    def stop():
        admission.cancelled = True

    admission.cancel = stop
    await active.route("live", addressed=True)
    assert active.message is not None and active.decision is not None
    topic = await active.agent.begin(active.access, active.message, active.decision)
    active.start(admission)
    try:
        async with active.agent.runtime() as runtime:
            task = await active.agent.submit(active.access, runtime, topic.id, "1", "live")

            async def interrupt(user):
                event = SimpleNamespace(
                    self_id="42",
                    data=SimpleNamespace(segments=[{"type": "text", "data": {"text": f"/群助手 取消 {task.id}"}}]),
                )
                ch = group_channel.GroupChannel(event, 100, user, 2, None, None)
                async with ch.store:
                    await ch.interrupt()

            await interrupt("8")
            assert not admission.cancelled
            await interrupt("7")
            assert admission.cancelled
    finally:
        await active.close()


async def test_group_tool_scope_does_not_authorize_private_or_other_targets(room):
    await room.run("现在的时间")
    scope = room.calls[-1]
    assert not scope.allow_business("get_cookies", False)
    assert not scope.allow_business("get_friend_list", False)
    assert not scope.allow_business("send_private_message", False)
    assert not scope.permits_call({"group_id": "101"})
    assert not scope.permits_call({"message_scene": "friend"})
    assert scope.permits_call({"group_id": "100"})


async def test_ordinary_questions_and_controls_do_not_initialize_task_components(room, monkeypatch):
    from hyperbot import GroupAgent

    from plugins.agent import group_channel, group_tasks, qq_review

    def unexpected(*args, **kwargs):
        pytest.fail("ordinary QA must not construct the task, review or decision model")

    monkeypatch.setattr(qq_review, "ResearchSupervisor", unexpected)
    monkeypatch.setattr(group_tasks, "AdvancedHarness", unexpected)
    monkeypatch.setattr(GroupAgent, "runtime", unexpected)
    monkeypatch.setattr(group_channel, "decision_model", unexpected)
    await room.run("/群助手 设置")
    await room.run("/群助手 规则 闲聊不用回复", role="admin", addressed=False)
    assert (await room.state()).profile.rules == "闲聊不用回复"
    await room.run("/群助手 话题")
    assert not room.calls
    for text in ("群公告怎么写？", "如何制定计划？", "调研报告怎么写？", "怎么禁言？", "提醒我这个词怎么翻译？"):
        await room.run(text)
        call = room.calls[-1]
        assert call.harness is None and call.decision_factory is None
        assert not call.allow_business("set_group_announcement", False)
        assert "task" not in call.capability.context
        assert text not in str(call.capability.context)
    assert len(room.calls) == 5
    assert all(t.task_id is None for t in (await room.state()).topics)


async def test_followups_and_chatter_use_the_right_topic_without_extra_models(room, monkeypatch):
    from plugins.agent import gateway, group_channel

    def unexpected(*args, **kwargs):
        pytest.fail("the reply is already determined")

    monkeypatch.setattr(group_channel, "decision_model", unexpected)
    monkeypatch.setattr(gateway, "_reply_check_should_reply", unexpected)
    await room.run("周五发布哪个版本？")
    one = room.calls[-1].capability.context["topic"]
    await room.run("明天天气如何？", user="8")
    two = room.calls[-1].capability.context["topic"]
    await room.run("那周五发布几点呢？", user="9", addressed=False)
    assert one != two and room.calls[-1].capability.context["topic"] == one
    assert "明天天气" not in str(room.calls[-1].capability.context)
    await room.run("后天呢？", user="9", reply=1002, addressed=False)
    assert room.calls[-1].capability.context["topic"] == two
    for text in ("谢谢！", "好的", "哈哈哈", "收到", "不用回", "别 回了"):
        assert not await room.run(text, user="9", reply=1002, addressed=False)
    assert not await room.run("继续", reply=777, addressed=False)
    assert not await room.run(
        "那周五发布几点呢？",
        addressed=False,
        segments=[
            {"type": "mention", "data": {"user_id": 9}},
            {"type": "text", "data": {"text": "那周五发布几点呢？"}},
        ],
    )
    assert len(room.calls) == len(room.sent) == 4
    await room.run(
        "群公告怎么写？",
        addressed=False,
        segments=[{"type": "mention", "data": {"user_id": 42}}, {"type": "text", "data": {"text": "群公告怎么写？"}}],
    )
    assert len(room.calls) == 5 and room.calls[-1].addressed


async def test_explicit_advanced_entry_and_receipt_bound_offer(room):
    room.opportunity = True
    await room.run("调研报告怎么写？", addressed=False)
    assert room.calls[-1].harness is None
    await room.run("谁能帮忙调研新款电脑", addressed=False)
    assert "需要我" in room.sent[-1]
    assert not await room.run("可以", addressed=False)
    assert not await room.run("可以", reply=2, addressed=False)
    assert not await room.run("可以", reply=1002, segments=[{"type": "forward", "data": {}}])
    assert len(room.calls) == 1
    await room.run("可以", user="8", addressed=False, reply=1002)
    assert room.calls[-1].harness.task.objective == "谁能帮忙调研新款电脑"
    await room.run("/群助手 执行 制定计划", addressed=False)
    assert room.calls[-1].harness.task.objective == "制定计划"
    await room.run("/群助手 模式 每条任务", role="admin")
    await room.run("翻译 Hello", addressed=False)
    assert room.calls[-1].harness.task.objective == "翻译 Hello"


async def test_auto_mode_sends_short_implicit_request_to_decision(room, monkeypatch):
    from plugins.agent import gateway

    decide = AsyncMock(return_value=True)
    monkeypatch.setattr(gateway, "_reply_check_should_reply", decide)
    await room.run("没网了", addressed=False)
    decide.assert_awaited_once()
    assert decide.await_args.args[:2] == (100, "没网了")
    assert len(room.calls) == 1


async def test_task_status_and_background_submission_skip_foreground_review(room, monkeypatch):
    from plugins.agent import qq_review

    def unexpected(*args, **kwargs):
        pytest.fail("no foreground candidate to review")

    monkeypatch.setattr(qq_review, "ResearchSupervisor", unexpected)
    await room.run("/群助手 后台 汇总本周消息")
    key = (await room.state()).topics[0].task_id
    await room.run(f"/群助手 查看 {key}")
    assert "汇总本周消息" in room.sent[-1]
    await room.run(f"/群助手 取消 {key}")
    assert "已取消" in room.sent[-1]
    assert not room.calls


@pytest.mark.usefixtures("offline_agent_eval")
async def test_qq_questions_reach_native_agent_without_a_task(room, monkeypatch):
    from pydantic_ai import Agent, Conversation

    from plugins.agent import handlers
    from test.integration.scripted_model import answer, scripted_model
    from utils.agents import cognitive
    from utils.agents.neutral_core import HyperBotCore
    from utils.database.qq_sessions import qq_session_metrics

    measured = qq_session_metrics["group_history_tokens_estimated"]
    calls = []
    conversations = []
    run = Agent.run

    async def track(self, *args, **kwargs):
        conversations.append(kwargs.get("conversation"))
        return await run(self, *args, **kwargs)

    monkeypatch.setattr(Agent, "run", track)
    model = scripted_model(
        observe=lambda names, parts: calls.append((names, parts)),
        responses=[answer("建议注明时间与地点。"), answer("可以写成周五下午三点。")],
    )
    monkeypatch.setattr(handlers, "HyperBotCore", HyperBotCore)
    monkeypatch.setattr(handlers, "chat_engine", cognitive.ChatEngine())
    monkeypatch.setattr(cognitive, "create_agent_model", lambda **_: model)
    monkeypatch.setattr(cognitive, "native_web_search_support", lambda *_: (False, "offline"))
    room.review = False
    await room.run("群公告怎么写？")
    await room.run("那周五几点？", user="9", reply=1001, addressed=False)
    await room.run("谢谢", user="9", reply=1002, addressed=False)
    assert room.sent == ["建议注明时间与地点。", "可以写成周五下午三点。"]
    assert len(calls) == 2 and str(calls[1][1]).count("建议注明时间与地点") == 1
    assert len(conversations) == 2 and all(isinstance(c, Conversation) for c in conversations)
    first, second = conversations
    assert first.conversation_id == second.conversation_id
    assert not first.messages and "建议注明时间与地点" in str(second.messages)
    assert "那周五几点" not in str(second.messages)
    assert qq_session_metrics["group_history_tokens_estimated"] > measured
    for names, _parts in calls:
        assert not {"delegate_task", "ask_user", "run_code", "add_task", "write_file", "set_group_name"} & names
    (topic,) = (await room.state()).topics
    assert topic.task_id is None and [entry.actor for entry in topic.entries] == ["7", "9"]


@pytest.mark.parametrize("limit", [1, 2, 4])
async def test_topic_capacity_and_serial_delivery(room, monkeypatch, limit):
    from plugins.agent import handlers
    from utils.agents.execution import managed_agent_turn
    from utils.configs import EnvConfig

    monkeypatch.setattr(EnvConfig, "GROUP_TOPIC_CONCURRENCY", limit)
    entered, release = asyncio.Event(), asyncio.Event()
    running = peak = sending = 0
    send = handlers.send_messages

    @managed_agent_turn
    async def generate(user_id, group_id):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        if running == limit:
            entered.set()
        await release.wait()
        running -= 1
        return {"response": {"messages": []}, "uni_messages": [], "should_reply": True}

    async def hook(scope):
        assert (await generate(scope.user_id, scope.group_id))["status"] == "success"

    async def deliver(*args):
        nonlocal sending
        sending += 1
        assert sending == 1
        await asyncio.sleep(0)
        result = await send(*args)
        sending -= 1
        return result

    room.hook = hook
    monkeypatch.setattr(handlers, "send_messages", deliver)
    questions = ("海洋潮汐", "星系演化", "铁路运输", "空气流动", "古代历史", "体育场馆")
    tasks = [asyncio.create_task(room.run(q, user=str(i))) for i, q in enumerate(questions, 10)]
    try:
        await asyncio.wait_for(entered.wait(), 8)
        assert len(room.calls) == limit
    finally:
        release.set()
        await asyncio.gather(*tasks)
    assert peak == limit and len(room.sent) == len(tasks)
    assert len((await room.state()).topics) == len(tasks)


async def test_busy_topic_does_not_block_another_topic(room, monkeypatch):
    from utils.configs import EnvConfig

    monkeypatch.setattr(EnvConfig, "GROUP_TOPIC_CONCURRENCY", 2)
    entered, release = asyncio.Event(), asyncio.Event()

    async def hook(scope):
        if scope.user_id == "7":
            entered.set()
            await release.wait()

    room.hook = hook
    first = asyncio.create_task(room.run("解释一下海浪"))
    await asyncio.wait_for(entered.wait(), 5)
    follow = asyncio.create_task(room.run("进一步解释一下", user="8", reply=1))
    try:
        await asyncio.wait_for(room.run("介绍一下火星", user="9"), 5)
        assert [scope.user_id for scope in room.calls] == ["7", "9"]
    finally:
        release.set()
        await asyncio.gather(first, follow)
    assert [scope.user_id for scope in room.calls] == ["7", "9", "8"]
    assert len((await room.state()).topics) == 2


async def test_room_limit_is_scoped_and_cancelled_topic_releases_its_slot(room, monkeypatch):
    from plugins.agent.group_channel import GroupAccount
    from utils.agents.runtime import _agent_locks
    from utils.configs import EnvConfig

    monkeypatch.setattr(EnvConfig, "GROUP_TOPIC_CONCURRENCY", 1)
    first = GroupAccount("42", 100, "7")
    second = GroupAccount("42", 100, "8")
    other = GroupAccount("42", 101, "7")
    entered = asyncio.Event()

    async def hold():
        entered.set()
        await asyncio.Event().wait()

    async def ready():
        return True

    async with first.store, second.store, other.store:
        task = asyncio.create_task(first.run_topic("a", hold))
        await asyncio.wait_for(entered.wait(), 2)
        queued = asyncio.create_task(second.run_topic("b", ready))
        try:
            assert await asyncio.wait_for(other.run_topic("a", ready), 2)
            assert not queued.done()
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert await asyncio.wait_for(queued, 2)
        assert not _agent_locks
