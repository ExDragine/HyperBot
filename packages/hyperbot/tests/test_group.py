import asyncio

import pytest
from pydantic_ai import Agent
from pydantic_ai.models.test import TestModel as NativeModel

from hyperbot import (
    AccessContext,
    Conflict,
    Denied,
    GroupAgent,
    GroupContext,
    GroupMessage,
    GroupProfile,
    Identity,
    SQLiteStore,
)


def access(actor="alice", bot="org", group="room"):
    return AccessContext(identity=Identity(actor_id=actor, realm_id=bot), scope_id=group)


def allow(a, action, details):
    return action not in {"group.manage", "group.lifecycle"} or a.identity.actor_id == "alice"


async def open_topic(g, a, id="1", text="release schedule", reply=None):
    msg = GroupMessage(id=id, text=text, reply_to=reply, addressed=True)
    return await g.begin(a, msg, await g.route(a, msg))


async def test_public_knowledge_and_native_capability(tmp_path):
    a, b = access(), access("bob")
    async with SQLiteStore(tmp_path) as db:
        g = GroupAgent(storage=db, authorize=allow)
        await g.configure(a, GroupProfile(persona="editor", rules="short", request_limit=4, tool_limit=2))
        await g.remember(a, "decision", "release", "friday", source="10")
        await g.remember(b, "member", "bob", "QA", source="11")
        with pytest.raises(Denied):
            await g.remember(b, "member", "alice", "spoof", source="12")
        with pytest.raises(Denied):
            await g.configure(b, GroupProfile(scopes=["mcp"]))
        with pytest.raises(Denied):
            await g.remember(a, "knowledge", "leak", "Bearer secret", source="13")
        for c in (access(group="other"), access(bot="other")):
            assert not (await g.state(c)).memory and not (await g.state(c)).profile.persona
        topic = await open_topic(g, a)
        await g.delivered(a, topic.id, "1", text="published", references=["101"])
    async with SQLiteStore(tmp_path) as db:
        g = GroupAgent(storage=db, authorize=allow)
        follow = await open_topic(g, b, "2", "where?", "101")
        assert follow.id == topic.id and follow.entries[0].answer == "published"
        cap = GroupContext(await g.state(b), topic.id)
        assert cap.limits(9, 1).request_limit == 4 and cap.limits(9, 1).tool_calls_limit == 1
        agent = Agent(NativeModel(custom_output_text="ok"), capabilities=[cap])
        output = await agent.run("confirm")
        transcript = str(output.all_messages())
        assert "friday" in transcript and "published" in transcript and "editor" in transcript
        await g.remember(a, "decision", "release", "monday", source="14")
        await g.withdraw(a, message_id="10")
        assert (await g.state(a)).memory[-1].value == "monday"
        assert await g.forget(b, "member", "bob")
        await g.withdraw(a, message_id="101")
        assert not (await g.state(a)).topics
        await g.withdraw(a, disband=True)
        assert not (await g.state(a)).memory


async def test_participation_modes_and_feedback():
    a = access()
    async with GroupAgent(authorize=allow) as g:
        calls = []

        async def opportunity():
            calls.append(1)
            return True

        async def route(i, **kwargs):
            return await g.route(a, GroupMessage(id=str(i), text="hello", **kwargs), opportunity=opportunity)

        await g.configure(a, GroupProfile(quiet_after=2))
        assert (await route(1)).action == "answer"
        assert (await route(2)).reason == "quiet" and len(calls) == 1
        assert (await route(3, addressed=True)).action == "answer"
        await g.configure(a, GroupProfile(mode="mention_only"))
        assert (await route(4)).action == "silent"
        await g.configure(a, GroupProfile(mode="always_awake"))
        assert (await route(5)).action == "answer"
        await g.configure(a, GroupProfile(mode="every_message_task"))
        assert (await route(6)).action == "task" and (await route(7, proactive=False)).action == "silent"
        assert len(calls) == 1
        await g.configure(a, GroupProfile())
        for i in ("8", "9"):
            msg = GroupMessage(id=i, text=i)
            topic = await g.begin(a, msg, await g.route(a, msg, opportunity=opportunity))
            await g.delivered(a, topic.id, i, text="offer", proactive=True)
        assert (await route(10)).reason == "quiet"
        assert (await route(11, addressed=True)).action == "answer"


async def test_threads_ambiguity_expiry_ownership_and_concurrency():
    now = [100.0]
    a, b = access(), access("bob")
    async with GroupAgent(authorize=allow, clock=lambda: now[0]) as g:
        one = await open_topic(g, a, "1", "apple release date")
        two = await open_topic(g, a, "2", "orange market price")
        assert one.id != two.id
        assert not (await g.route(a, GroupMessage(id="3", text="继续", addressed=True))).matched
        matched = await g.route(b, GroupMessage(id="4", text="apple release details", addressed=True))
        assert matched.topic_id == one.id
        with pytest.raises(Denied):
            await g.control(b, one.id, "muted")
        await g.control(a, one.id, "muted")
        msg = GroupMessage(id="5", reply_to="1", text="继续", addressed=True)
        assert (await g.route(b, msg)).action == "silent"
        await g.control(a, one.id, "open")
        await asyncio.gather(*(open_topic(g, b, str(i), "update", "1") for i in range(6, 11)))
        assert len((await g.state(a)).topic(one.id).entries) == 6
        await g.control(a, one.id, "closed")
        assert (await g.route(b, msg)).reason == "closed"
        now[0] += 1900
        assert not (await g.route(b, msg)).matched


async def test_task_handoff_is_owner_bound_and_reuses_atlas():
    a, b = access(), access("bob")
    async with GroupAgent(authorize=allow) as g:
        topic = await open_topic(g, a)

        async def harness(turn):
            return "done"

        async with g.runtime(harness=harness, verifier=lambda task: task["result"] == "done") as runtime:
            with pytest.raises(Denied):
                await g.submit(b, runtime, topic.id, "1", "work")
            task = await g.submit(a, runtime, topic.id, "1", "work")
            with pytest.raises(KeyError):
                await runtime.get(b, task.id)
            with pytest.raises(Denied):
                await g.status(b, topic.id, task.id, "completed")
            msg = GroupMessage(id="2", reply_to="1", text="check Linux")
            decision = await g.route(b, msg)
            assert decision.action == "supplement"
            await g.begin(b, msg, decision)
            with pytest.raises(Conflict):
                await g.submit(b, runtime, topic.id, "2", "replace")
            completed = await runtime.tick(a, task.id)
            assert completed.status == "completed"
            await g.status(a, topic.id, task.id, completed.status)
            assert not (await g.state(b)).topic(topic.id).active
            await g.withdraw(a, message_id="1")
            with pytest.raises(KeyError):
                await runtime.get(a, task.id)


async def test_semantic_followup_cannot_invent_topics_or_permissions():
    a = access()
    async with GroupAgent(authorize=allow) as g:
        one = await open_topic(g, a, "1", "deployment and canary")
        await open_topic(g, a, "2", "vacation policy")

        async def ask(key, confidence):
            return await g.route(
                access("bob"),
                GroupMessage(id="3", text="那怎么回滚呢？", addressed=True),
                topic_model=lambda: NativeModel(
                    custom_output_args={"topic_id": key, "confidence": confidence}
                ),
            )

        decision = await ask(one.id, 0.95)
        assert decision.topic_id == one.id and decision.action == "answer"
        assert not (await ask("made-up", 0.99)).matched
        assert not (await ask(one.id, 0.4)).matched


async def test_denied_access_by_default():
    async with GroupAgent() as g:
        with pytest.raises(Denied):
            await g.route(access(), GroupMessage(id="1", text="x"))


@pytest.mark.parametrize(
    "text", ["群公告怎么写？", "如何制定计划？", "调研报告的格式", "深入研究一下这个问题", "step by step"]
)
async def test_qa_is_default_even_when_work_is_mentioned(text):
    a = access()
    async with GroupAgent(authorize=allow) as g:
        for mode in ("auto", "mention_only", "always_awake"):
            await g.configure(a, GroupProfile(mode=mode))
            msg = GroupMessage(id="1", addressed=True, text=text)
            assert (await g.route(a, msg)).action == "answer"
            assert (await g.route(a, msg.model_copy(update={"task": True}))).action == "task"
        await g.configure(a, GroupProfile())
        indirect = GroupMessage(id="2", text=text)
        assert (await g.route(a, indirect, opportunity=lambda: True)).action == "answer"


async def test_quiet_endings_and_unrelated_members_do_not_call_topic_model():
    a, b = access(), access("bob")
    async with GroupAgent(authorize=allow) as g:
        topic = await open_topic(g, a, text="北京天气预报")
        await g.delivered(a, topic.id, "1", text="周五降雨概率较高", references=["101"])

        def unexpected():
            pytest.fail("unnecessary classification")

        for text, reply in (
            ("我也在北京", "1"),
            ("谢谢！", "101"),
            ("好", "101"),
            ("收到", None),
            ("那明天呢？", "other"),
        ):
            msg = GroupMessage(id="2", text=text, reply_to=reply)
            decision = await g.route(b, msg, topic_model=unexpected, opportunity=unexpected)
            assert decision.action == "silent"
        msg = GroupMessage(id="3", text="那我先去吃饭了")
        assert not (await g.route(a, msg, topic_model=unexpected)).matched
        msg = GroupMessage(id="4", text="群公告怎么写？", addressed=True)
        assert not (await g.route(a, msg, topic_model=unexpected, opportunity=unexpected)).matched
        for who, text in ((a, "那明天呢？"), (a, "上海呢？"), (a, "为什么？"), (b, "那周五降雨概率呢？")):
            msg = GroupMessage(id="5", text=text)
            decision = await g.route(who, msg, topic_model=unexpected, opportunity=unexpected)
            assert decision.action == "answer" and decision.topic_id == topic.id
        # A semantic match alone cannot override the unsolicited-reply gate.
        msg = GroupMessage(id="6", text="那在哪里呢？")
        assert (await g.route(b, msg, topic_model=unexpected, opportunity=lambda: False)).action == "silent"


async def test_unrelated_speech_does_not_redirect_active_work():
    a, b = access(), access("bob")
    async with GroupAgent(authorize=allow) as g, g.runtime() as runtime:
        topic = await open_topic(g, a, text="比较 Linux Windows")
        await g.submit(a, runtime, topic.id, "1", "compare")
        msg = GroupMessage(id="2", text="Linux Windows 都可以")
        assert (await g.route(b, msg)).action == "silent"
        question = msg.model_copy(update={"addressed": True})
        assert not (await g.route(b, question)).matched
        assert (await g.route(b, msg.model_copy(update={"reply_to": "1"}))).action == "supplement"
        assert (await g.route(b, GroupMessage(id="3", reply_to="1", text="收到"))).action == "silent"


async def test_short_native_qa_has_only_the_selected_history_and_keeps_quoted_answer():
    a = access()
    async with GroupAgent(authorize=allow) as g:
        topic = await open_topic(g, a, text="first question")
        await g.delivered(a, topic.id, "1", text="old answer", references=["101"])
        for i in range(2, 8):
            await open_topic(g, a, str(i), f"related {i}", "1")
        b = access("bob")
        msg = GroupMessage(id="8", text="specific question", reply_to="101")
        await g.begin(b, msg, await g.route(b, msg))
        cap = await g.session(b, topic.id, current=msg)
        history = cap.context["public_conversation"]
        assert [e["id"] for e in history] == ["1", "5", "6", "7"]
        assert history[0]["answer"] == "old answer" and history[0]["actor"] == "alice"
        assert "task" not in cap.context and cap.get_toolset() is None
        agent = Agent(NativeModel(call_tools=[], custom_output_text="brief"), capabilities=[cap])
        result = await agent.run(msg.text, conversation=cap.conversation)
        transcript = str(result.all_messages())
        assert transcript.count("specific question") == transcript.count("old answer") == 1
        assert "一到三句" in transcript
        assert (
            "一到三句" not in GroupContext(await g.state(a), topic.id, extra={"plan": []}).get_instructions()
        )


async def test_session_projects_only_the_live_topic_across_restart(tmp_path):
    owner, member = access(), access("bob")
    async with SQLiteStore(tmp_path) as db:
        group = GroupAgent(storage=db, authorize=allow)
        topic = await open_topic(group, owner, "q1", "launch")
        await group.delivered(owner, topic.id, "q1", text="public date", references=["r1"])
        other = await open_topic(group, owner, "q2", "unrelated topic")
        before = (await group.session(owner, topic.id)).conversation
    async with SQLiteStore(tmp_path) as db:
        group = GroupAgent(storage=db, authorize=allow)
        public = (await group.session(member, topic.id)).conversation
        separate = (await group.session(member, other.id)).conversation
        assert before.conversation_id == public.conversation_id != separate.conversation_id
        assert "public date" in str(public.messages) and "public date" not in str(separate.messages)
        assert "unrelated topic" not in str(public.messages)
        assert all(m.kind == "request" for m in public.messages)
        await group.control(owner, topic.id, "muted")
        with pytest.raises(Denied):
            await group.session(member, topic.id)
        await group.withdraw(owner, message_id="r1")
        with pytest.raises(KeyError):
            await group.session(member, topic.id)
    assert not (tmp_path / "conversations.sqlite").exists()


async def test_two_queued_acceptances_cannot_start_the_same_invitation_twice():
    a, b = access(), access("bob")
    async with GroupAgent(authorize=allow) as g:
        msg = GroupMessage(id="1", text="谁能帮忙调研新款电脑")
        decision = await g.route(a, msg, opportunity=lambda: True)
        assert decision.action == "offer"
        topic = await g.begin(a, msg, decision)
        await g.delivered(a, topic.id, "1", text="offer", references=["101"], offered=True)
        first = GroupMessage(id="2", text="可以", reply_to="101")
        later = GroupMessage(id="3", text="好的", reply_to="101")
        one, two = await asyncio.gather(g.route(a, first), g.route(b, later))
        assert one.reason == two.reason == "accepted"
        await g.begin(a, first, one)
        with pytest.raises(Conflict, match="invitation expired"):
            await g.begin(b, later, two)


async def test_memory_scope_upgrades_only_the_previous_default(tmp_path):
    a = access()
    previous = ["web", "skills", "workspace", "platform", "media", "team", "code"]
    async with SQLiteStore(tmp_path) as db:
        g = GroupAgent(storage=db, authorize=allow)
        assert "memory" in (await g.state(a)).profile.scopes
        await db.apply(
            "groups", a.scope, lambda s: s.update(profile={"scopes": previous, "mode": "mention_only"})
        )
        profile = (await g.state(a)).profile
        assert profile.scopes == [*previous, "memory"] and profile.mode == "mention_only"
        await db.apply("groups", a.scope, lambda s: s.update(profile={"scopes": ["web"]}))
        assert (await g.state(a)).profile.scopes == ["web"]
        await g.configure(a, GroupProfile(scopes=previous))
        assert (await g.state(a)).profile.scopes == previous
        await g.configure(a, GroupProfile(scopes=[*previous, "memory", "mcp"]))
        assert "memory" in (await g.state(a)).profile.scopes
