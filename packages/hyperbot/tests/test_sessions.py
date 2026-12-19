"""Exercise real Conversation, Agent.run and Harness stores without network calls."""

from copy import deepcopy
from dataclasses import replace
from decimal import Decimal

import pytest
from pydantic_ai import Agent, Conversation, DeferredToolRequests, DeferredToolResults, Tool, UsageLimits
from pydantic_ai.conversation import ConversationTypeAdapter
from pydantic_ai.conversation_store import ConversationConflict, InMemoryConversationStore
from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.models.test import TestModel as NativeModel
from pydantic_ai.usage import RunUsage

from hyperbot import Atlas, Denied, Identity, SessionKey, SessionWindow, SQLiteStore
from hyperbot.sessions import _turn_limits, split_history


def model(text="answer"):
    return Agent(NativeModel(custom_output_text=text, call_tools=[]))


async def test_sqlite_reopens_approved_turns_with_fresh_limits(tmp_path, a, allow):
    limits = UsageLimits(request_limit=1, tool_calls_limit=0)
    async with SQLiteStore(tmp_path) as db:
        chat = Atlas(storage=db, authorize=allow).session(a)
        assert not (await chat.load()).messages
        first = await chat.run(model(), "original", usage_limits=limits, commit=False)
        assert not (await chat.load()).messages
        await chat.save(first)
        assert first.conversation.revision
        await chat.run(model("discard"), "unsent", commit=False, usage_limits=limits)
    assert (tmp_path / "conversations.sqlite").exists()

    async with SQLiteStore(tmp_path) as db:
        chat = Atlas(storage=db, authorize=allow).session(a)
        calls = []

        def observe(messages, info):
            calls.append([part.content for msg in messages for part in msg.parts])
            return ModelResponse(parts=[TextPart("continued")])

        result = await chat.run(Agent(FunctionModel(observe)), "next", usage_limits=limits)
        assert calls == [["original", "answer", "next"]]
        assert len(result.new_messages()) == 2
        loaded = await chat.load()
        assert loaded.usage.requests == 2
        assert len(loaded.messages) == 4
        assert loaded.conversation_id == first.conversation.conversation_id == chat.key.id
        assert loaded.revision == result.conversation.revision != first.conversation.revision
        assert limits.request_limit == 1


async def test_scope_fork_deletion_and_stale_candidates(a, allow):
    backend = InMemoryConversationStore()
    async with SQLiteStore(conversation_store=backend) as db:
        atlas = Atlas(storage=db, authorize=allow)
        session = atlas.session(a, "project")
        first = await session.run(model(), "alpha", commit=False)
        stale = await session.run(model(), "beta", commit=False)
        await session.save(first)
        with pytest.raises(ConversationConflict):
            await session.save(stale)
        assert "beta" not in str((await session.load()).messages)
        for other in (
            atlas.session(a, "other"),
            atlas.session(a.model_copy(update={"scope_id": "elsewhere"}), "project"),
            atlas.session(
                a.model_copy(update={"identity": Identity(realm_id="r", actor_id="two")}), "project"
            ),
            atlas.session(
                a.model_copy(update={"identity": Identity(realm_id="s", actor_id="one")}), "project"
            ),
        ):
            assert not (await other.load()).messages
            with pytest.raises(Denied):
                await other.save(first)
        assert await backend.load(session.key.id, scope="unrelated") is None
        branch = await session.fork("experiment")
        assert len((await branch.load()).messages) == 2
        await branch.run(model(), "branch only")
        assert "branch only" not in str((await session.load()).messages)
        pending = await session.run(model(), "last", commit=False)
        await session.delete()
        with pytest.raises(ConversationConflict):
            await session.save(pending)
        assert not (await session.load()).messages
        assert len((await branch.load()).messages) == 4


async def test_deferred_approval_round_trip_does_not_repeat_a_tool(tmp_path, a, allow):
    executed = []

    async def publish(text: str) -> str:
        executed.append(text)
        return "published"

    def respond(messages, info):
        if not executed:
            return ModelResponse(parts=[ToolCallPart("publish", {"text": "draft"}, tool_call_id="act")])
        return ModelResponse(parts=[TextPart("done")])

    def agent():
        return Agent(
            FunctionModel(respond),
            tools=[Tool(publish, requires_approval=True)],
            output_type=[str, DeferredToolRequests],
        )

    async with SQLiteStore(tmp_path) as db:
        chat = Atlas(storage=db, authorize=allow).session(a)
        paused = await chat.run(agent(), "publish")
        assert isinstance(paused.output, DeferredToolRequests) and executed == []
    async with SQLiteStore(tmp_path) as db:
        chat = Atlas(storage=db, authorize=allow).session(a)
        pending = (await chat.load()).deferred_tool_requests
        assert pending and pending.approvals[0].tool_call_id == "act"
        result = await chat.run(agent(), deferred_tool_results=DeferredToolResults(approvals={"act": True}))
        assert result.output == "done" and executed == ["draft"]
        assert (await chat.load()).deferred_tool_requests is None
        assert (await chat.run(agent(), "status")).output == "done" and executed == ["draft"]


async def test_authorization_expiration_and_search(a, now):
    permitted = {"session.read", "session.write"}
    access = a.model_copy(update={"credential": "Bearer private-credential", "expires_at": now[0] + 1})
    async with SQLiteStore() as db:
        atlas = Atlas(storage=db, authorize=lambda _, op, details: op in permitted, clock=lambda: now[0])
        chat = atlas.session(access)
        await chat.run(model("oranges"), "tangerines")
        other = atlas.session(access, "other")
        await other.run(model("secret"), "tangerines")
        cap = chat.search_capability()
        assert cap.scope == "conversation"
        options = dict(run_id=None, limit=5, context_lines=1)
        matches = await cap.source.search("tangerines", conversation_id=chat.key.id, **options)
        assert "tangerines" in str(matches) and "secret" not in str(matches)
        with pytest.raises(Denied):
            await cap.source.search("tangerines", conversation_id=other.key.id, **options)
        with pytest.raises(Denied):
            await chat.run(model("private-credential"), "oops")
        with pytest.raises(Denied):
            await chat.run(model(), ["hello", "private-credential"], commit=False)
        with pytest.raises(Denied):
            await atlas.session(access, "private-credential").load()
        with pytest.raises(Denied):
            await chat.delete()
        pending = await chat.run(model(), "candidate", commit=False)
        permitted.remove("session.write")
        with pytest.raises(Denied):
            await chat.save(pending)
        now[0] += 1
        with pytest.raises(Denied):
            await cap.source.search("tangerines", conversation_id=chat.key.id, **options)
        with pytest.raises(Denied):
            await chat.load()
    with pytest.raises(RuntimeError):
        _ = db.conversations


async def test_native_search_tool_only_reads_the_current_thread(a, allow, tmp_path):
    async with SQLiteStore(tmp_path) as db:
        atlas = Atlas(storage=db, authorize=allow)
        chat = atlas.session(a)
        await chat.run(model("launch on friday"), "tangerines")
        await atlas.session(a, "other").run(model("unrelated notes"), "tangerines")
        matches = []

        def ask(messages, info):
            assert any(tool.name == "search_conversation_history" for tool in info.function_tools)
            if not matches and isinstance(messages[-1].parts[-1], UserPromptPart):
                return ModelResponse(
                    parts=[ToolCallPart("search_conversation_history", {"query": "tangerines"})]
                )
            matches.append(str(messages[-1].parts[0].content))
            return ModelResponse(parts=[TextPart("done")])

        agent = Agent(FunctionModel(ask), capabilities=[chat.search_capability()])
        result = await chat.run(agent, "look up the launch", usage_limits=UsageLimits(request_limit=2))
        assert result.output == "done" and len(matches) == 1
        assert "friday" in matches[0] and "unrelated notes" not in matches[0]


def test_projected_host_history_is_native_and_uses_no_store(a):
    key = SessionKey.personal(a)
    transcript = [
        ModelRequest(
            parts=[UserPromptPart("hello")], instructions="old rules", metadata={"id": "private-source"}
        ),
        ModelResponse(parts=[TextPart("there")]),
    ]
    prior = key.project(transcript)
    assert isinstance(prior, Conversation)
    assert [p.content for m in prior.messages for p in m.parts] == ["hello", "there"]
    assert prior.conversation_id == key.id != SessionKey.topic(a, "default").id
    assert not prior.usage.has_values() and not prior.deferred_tool_requests
    serialized = ConversationTypeAdapter.dump_json(prior)
    assert b"private-source" not in serialized and b"old rules" not in serialized
    merged = ModelRequest(parts=[*prior.messages[0].parts, UserPromptPart("hello")])
    history, live = split_history(deepcopy([merged, prior.messages[1]]))
    assert [part.content for part in history] == ["hello", "there"]
    assert history[0].source_id == "private-source"
    assert len(live) == 1 and len(live[0].parts) == 1
    assert live[0].parts[0].content == "hello"
    with pytest.raises(ValueError):
        key.project([ModelResponse(parts=[ToolCallPart("write", {})])])


def test_absolute_and_turn_limits():
    limits = UsageLimits(
        request_limit=2,
        input_tokens_limit=100,
        output_tokens_limit=10,
        tool_calls_limit=3,
        total_tokens_limit=110,
        cost_limit=Decimal("0.1"),
        per_request_input_tokens_limit=80,
    )
    prior = RunUsage(requests=15, tool_calls=7, input_tokens=250, output_tokens=44, cost=Decimal("0.9"))
    assert _turn_limits(limits, prior) == replace(
        limits,
        request_limit=17,
        tool_calls_limit=10,
        input_tokens_limit=350,
        output_tokens_limit=54,
        total_tokens_limit=404,
        cost_limit=Decimal("1"),
    )
    assert _turn_limits(UsageLimits(request_limit=None), prior).request_limit is None


def test_window_selects_whole_turns_and_handles_unknown_models():
    window = SessionWindow(20, 0.5, 32)
    items = ["orphan", "user", "reply", "user", "reply"]

    def fit(reserved, margin=1):
        return window.select(
            items,
            starts_turn=lambda v: v == "user",
            tokens=lambda _: 4,
            reserved_tokens=reserved,
            margin=margin,
        )

    assert fit(0) == items[1:]
    assert fit(0, 1.5) == items[3:]
    assert fit(22) == items[3:]
    assert fit(26) == []
    assert fit(33) == []
    assert SessionWindow(40000).available() == 8000
    with pytest.raises(ValueError):
        fit(0, 0.5)


def test_quote_priority_preserves_pairs_and_chronological_order():
    items = ["quoted", "answer", "middle", "answer", "recent", "answer"]
    options = dict(starts_turn=lambda m: m != "answer", tokens=lambda _: 1, preferred=lambda m: m == "quoted")
    assert SessionWindow(4).select(items, **options) == ["quoted", "answer", "recent", "answer"]
    assert SessionWindow(2).select(items, **options) == ["quoted", "answer"]
    assert SessionWindow(1).select(items, **options) == []
    options["tokens"] = lambda m: 50 if m == "quoted" else 1
    assert SessionWindow(2).select(items, **options) == ["recent", "answer"]
