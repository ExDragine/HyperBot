"""Focused tests for the production QQ neutral boundary."""

# ruff: noqa: S101

from decimal import Decimal
from types import SimpleNamespace

import pytest

from core.contracts import AgentArtifact, AgentResponse
from core.contracts.delivery import DeliveryResult
from core.runtime.runtime_gateway import HyperBotRuntime
from test.configuration import overrides


def _context(agent, **overrides):
    values = {
        "event": SimpleNamespace(self_id="42"),
        "user_id": "7",
        "user_name": "Alice",
        "event_id": 9,
        "group_id": 100,
        "msg_time": 1_000,
        "text": "hello",
        "quoted_images": [],
        "images": [],
        "videos": [],
        "audio": [],
        "recent_images": [],
        "attachments": [],
        "reply_to": None,
        "reply_seq": None,
        "direct_mention": True,
        "message_id": None,
    }
    values.update(overrides)
    return agent.AgentRequestContext(**values)


@pytest.fixture
def agent(monkeypatch):
    import nonebot

    monkeypatch.setattr(nonebot, "require", lambda *_args, **_kwargs: None)
    from plugins.agent import handlers

    return handlers


def test_neutral_path_accepts_all_normalized_message_shapes(agent, monkeypatch):
    context = _context(agent)
    assert agent._qq_neutral_eligible(context) is True
    assert agent._qq_neutral_eligible(_context(agent, group_id=None)) is True
    assert agent._qq_neutral_eligible(_context(agent, images=[b"image"])) is True
    assert agent._qq_neutral_eligible(_context(agent, audio=[b"audio"])) is True
    assert agent._qq_neutral_eligible(_context(agent, videos=[b"video"])) is True
    assert agent._qq_neutral_eligible(
        _context(agent, images=[b"image"], attachments=[{"kind": "image", "path": "/memory/image.png"}])
    ) is True
    assert agent._qq_neutral_eligible(
        _context(agent, current_attachments=[{"kind": "file", "path": "/memory/file.txt"}])
    ) is True
    assert agent._qq_neutral_eligible(
        _context(agent, recent_attachments=[{"kind": "file", "path": "/memory/recent.txt"}])
    ) is True
    assert agent._qq_neutral_eligible(
        _context(agent, recent_attachments=[{"path": "/memory/unknown.bin"}])
    ) is True
    assert agent._qq_neutral_eligible(_context(agent, recent_images=[b"recent-image"])) is True
    assert agent._qq_neutral_eligible(_context(agent, reply_to={"message_id": "1"})) is True
    assert agent._qq_neutral_eligible(_context(agent, reply_seq=17)) is True
    assert agent._qq_neutral_eligible(
        _context(agent, reply_seq=17, reply_to={"message_id": "17", "content": "quoted"})
    ) is True
    assert agent._qq_neutral_eligible(
        _context(agent, reply_to={"message_id": "1"}, attachments=[{"path": "x"}])
    ) is True

    assert agent._qq_neutral_eligible(_context(agent, message_id=11)) is True


@pytest.mark.asyncio
async def test_agent_failure_sends_one_notice_without_legacy_retry(agent, monkeypatch):
    sent = []

    class FailingCore:
        async def run(self, request, *, tools=(), progress_reporter=None):
            raise RuntimeError("boom")

    async def send_messages(*args, **kwargs):
        sent.append((args, kwargs))
        return DeliveryResult(attempted=1, sent=1)

    monkeypatch.setattr(agent, "HyperBotCore", lambda *_args, **_kwargs: FailingCore())
    monkeypatch.setattr(agent, "send_messages", send_messages)
    class Database:
        async def insert(self, **kwargs):
            return None

    monkeypatch.setattr(agent.storage, "messages_db", Database())

    result = await agent._run_qq_neutral(_context(agent), [])
    assert result is True
    assert len(sent) == 1
    assert "boom" not in sent[0][0][2]["messages"][0].content


@pytest.mark.asyncio
async def test_private_neutral_uses_neutral_delivery_scope(agent, monkeypatch):
    sent = []

    class Core:
        async def run(self, request, *, tools=(), progress_reporter=None):
            assert request.current.conversation.kind == "private"
            return AgentResponse(text="private reply")

    async def send_messages(group_id, message_id, response):
        sent.append((group_id, message_id, response))
        return DeliveryResult(attempted=1, sent=1)

    class Database:
        async def insert(self, **kwargs):
            return None

    monkeypatch.setattr(agent, "HyperBotCore", lambda *_args, **_kwargs: Core())
    monkeypatch.setattr(agent, "send_messages", send_messages)
    monkeypatch.setattr(agent.storage, "messages_db", Database())

    result = await agent._run_qq_neutral(_context(agent, group_id=None), [])
    assert result is True
    assert len(sent) == 1
    assert sent[0][0:2] == (None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("group_id", [pytest.param(None, id="private"), pytest.param(100, id="group")])
async def test_neutral_path_delivers_only_final_reply(agent, monkeypatch, group_id):
    seen = []
    sent = []

    class Core:
        async def run(self, request, *, tools=(), progress_reporter=None):
            seen.append(progress_reporter)
            return AgentResponse(text="ok")

    async def send_messages(target_group_id, _reply_id, response):
        sent.append((target_group_id, agent.outgoing_message_content(response["messages"][-1])))
        return DeliveryResult(attempted=1, sent=1)

    class Database:
        async def insert(self, **kwargs):
            return None

    monkeypatch.setattr(agent, "HyperBotCore", lambda *_args, **_kwargs: Core())
    monkeypatch.setattr(agent, "send_messages", send_messages)
    monkeypatch.setattr(agent.storage, "messages_db", Database())

    result = await agent._run_qq_neutral(_context(agent, group_id=group_id), [])

    assert result is True
    assert seen == [None]
    assert sent == [(group_id, "ok")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("context_options", "error_code", "should_notify"),
    [
        pytest.param({"direct_mention": False}, "weekly_quota_exceeded", False, id="proactive"),
        pytest.param({"direct_mention": True}, "weekly_quota_exceeded", True, id="mentioned"),
        pytest.param(
            {"direct_mention": False, "group_channel": SimpleNamespace(addressed=True, wake_prefix="bot")},
            "weekly_quota_exceeded", True, id="wake-word",
        ),
        pytest.param({"group_id": None, "direct_mention": False}, "weekly_quota_exceeded", True, id="private"),
        pytest.param({"direct_mention": False}, "budget_exceeded", True, id="other-limit"),
    ],
)
async def test_weekly_exhaustion_obeys_qq_addressing(agent, monkeypatch, context_options, error_code, should_notify):
    from unittest.mock import AsyncMock

    # The same display text for both errors ensures routing uses the stable error code.
    chat = AsyncMock(return_value={
        "status": "failed", "error_code": error_code, "error": "LimitExceeded",
        "response": {"messages": [agent.agent_reply("额度提示")]},
    })
    send = AsyncMock(return_value=DeliveryResult(attempted=1, sent=1))
    db = SimpleNamespace(qq_sessions=SimpleNamespace(silent=AsyncMock()), insert=AsyncMock())
    monkeypatch.setattr(agent, "prompt_runtime", HyperBotRuntime(SimpleNamespace(chat_agent=chat)))
    monkeypatch.setattr(agent, "send_messages", send)
    monkeypatch.setattr(agent.storage, "messages_db", db)
    context = _context(agent, message_id=18, **context_options)
    turn = agent.QqTurnContext(history=[], own_messages=[], group_background=[], later_replies=[])

    assert await agent._run_qq_neutral(context, [], turn) is should_notify
    chat.assert_awaited_once()
    db.insert.assert_not_awaited()
    if should_notify:
        send.assert_awaited_once()
        assert agent.outgoing_message_content(send.await_args_list[0].args[2]["messages"][0]) == "额度提示"
        db.qq_sessions.silent.assert_not_awaited()
    else:
        send.assert_not_awaited()
        db.qq_sessions.silent.assert_awaited_once_with(18)


@pytest.mark.asyncio
async def test_weekly_warning_follows_confirmed_answers_only(agent, monkeypatch):
    from unittest.mock import AsyncMock

    from pydantic_ai_harness.spend_limits import SpendEntry
    from sqlalchemy import create_engine

    from core.application.qq.qq_turn import current_turn
    from core.infrastructure import spend
    from core.infrastructure.weekly_budget import WeeklyBudget

    monkeypatch.setattr("core.adapters.milky.quota.QuotaAccount", WeeklyBudget)

    engine = create_engine("sqlite://")
    monkeypatch.setattr(spend, "get_engine", lambda: engine)
    monkeypatch.setattr("core.adapters.milky.quota.weekly_limit", AsyncMock(return_value=100))
    quota = WeeklyBudget("7", 100)
    (status,) = await quota.limits.status(scope=quota._scope())
    await quota.store.add_many([SpendEntry(key=status.key, usd=Decimal(90))])
    sent = []
    notices = iter([DeliveryResult(1, 0), DeliveryResult(1, 0, uncertain=True)])

    class Core:
        async def run(self, request, **kwargs):
            current_turn("7", agent_context.group_id).low_weekly_quota = True
            return AgentResponse(text="ok")

    async def send_messages(group, reply_id, response):
        text = agent.outgoing_message_content(response["messages"][-1])
        if text == "ok":
            return DeliveryResult(1, int(agent_context.event_id != 8))
        sent.append((group, reply_id, text))
        return next(notices)

    insert = AsyncMock(return_value=None)
    monkeypatch.setattr(agent, "HyperBotCore", lambda *_args, **_kwargs: Core())
    monkeypatch.setattr(agent, "send_messages", send_messages)
    monkeypatch.setattr(agent.storage, "messages_db", SimpleNamespace(insert=insert))
    for agent_context in (
        _context(agent, direct_mention=False),  # Unsolicited group reply.
        _context(agent, event_id=8),  # Answer failed.
        _context(agent),  # QQ rejected the warning, so another turn can try.
        _context(agent, group_id=None),  # Unknown outcome, never repeat.
        _context(agent),
    ):
        await agent._run_qq_neutral(agent_context, [])
    assert [(group, reply_id) for group, reply_id, _ in sent] == [(100, 9), (None, None)]
    assert all("10%" in text for _, _, text in sent)
    assert insert.await_count == 4
    assert all(call.kwargs["content"] == "ok" for call in insert.await_args_list)


@pytest.mark.asyncio
async def test_media_neutral_passes_current_downloads_through_neutral_message(agent, monkeypatch):
    seen = []

    class Core:
        async def run(self, request, *, tools=(), progress_reporter=None):
            seen.append(request.current.parts)
            return AgentResponse(text="media reply")

    async def send_messages(*args, **kwargs):
        return DeliveryResult(attempted=1, sent=1)

    class Database:
        async def insert(self, **kwargs):
            return None

    monkeypatch.setattr(agent, "HyperBotCore", lambda *_args, **_kwargs: Core())
    monkeypatch.setattr(agent, "send_messages", send_messages)
    monkeypatch.setattr(agent.storage, "messages_db", Database())

    result = await agent._run_qq_neutral(
        _context(agent, images=[b"image"], audio=[b"audio"], videos=[b"video"]), []
    )
    assert result is True
    assert [type(part).__name__ for part in seen[0]] == [
        "TextPart",
        "ImagePart",
        "AudioPart",
        "VideoPart",
    ]


@pytest.mark.asyncio
async def test_file_neutral_passes_current_staged_ref_through_neutral_message(agent, monkeypatch):
    seen = []

    class Core:
        async def run(self, request, *, tools=(), progress_reporter=None):
            seen.append(request.current.parts)
            return AgentResponse(text="file reply")

    async def send_messages(*args, **kwargs):
        return DeliveryResult(attempted=1, sent=1)

    class Database:
        async def insert(self, **kwargs):
            return None

    monkeypatch.setattr(agent, "HyperBotCore", lambda *_args, **_kwargs: Core())
    monkeypatch.setattr(agent, "send_messages", send_messages)
    monkeypatch.setattr(agent.storage, "messages_db", Database())

    result = await agent._run_qq_neutral(
        _context(agent, current_attachments=[{"kind": "file", "path": "/memory/report.txt", "file_name": "report.txt"}]),
        [],
    )

    assert result is True
    assert [type(part).__name__ for part in seen[0]] == ["TextPart", "FilePart"]
    assert seen[0][1].url == "/memory/report.txt"


@pytest.mark.asyncio
async def test_recent_media_neutral_preserves_source_marker_and_parts(agent, monkeypatch):
    seen = []

    class Core:
        async def run(self, request, *, tools=(), progress_reporter=None):
            seen.append(request.current.parts)
            return AgentResponse(text="recent reply")

    async def send_messages(*args, **kwargs):
        return DeliveryResult(attempted=1, sent=1)

    class Database:
        async def insert(self, **kwargs):
            return None

    monkeypatch.setattr(agent, "HyperBotCore", lambda *_args, **_kwargs: Core())
    monkeypatch.setattr(agent, "send_messages", send_messages)
    monkeypatch.setattr(agent.storage, "messages_db", Database())

    result = await agent._run_qq_neutral(
        _context(
            agent,
            recent_images=[b"recent-image"],
            recent_attachments=[{"kind": "file", "path": "/memory/recent.txt", "file_name": "recent.txt"}],
        ),
        [],
    )

    assert result is True
    assert [type(part).__name__ for part in seen[0]] == ["TextPart", "TextPart", "ImagePart", "FilePart"]
    assert seen[0][1].text == "[以下媒体来自用户刚才发送的历史消息]"


@pytest.mark.asyncio
async def test_quote_neutral_maps_resolved_snapshot_and_media(agent, monkeypatch):
    seen = []

    class Core:
        async def run(self, request, *, tools=(), progress_reporter=None):
            seen.append(request.current)
            return AgentResponse(text="quote reply")

    async def send_messages(*args, **kwargs):
        return DeliveryResult(attempted=1, sent=1)

    class Database:
        async def insert(self, **kwargs):
            return None

    monkeypatch.setattr(agent, "HyperBotCore", lambda *_args, **_kwargs: Core())
    monkeypatch.setattr(agent, "send_messages", send_messages)
    monkeypatch.setattr(agent.storage, "messages_db", Database())

    result = await agent._run_qq_neutral(
        _context(
            agent,
            text="",
            reply_seq=8,
            reply_to={"message_id": "8", "content": "quoted", "attachments": []},
            quoted_images=[b"quoted-image"],
        ),
        [],
    )

    assert result is True
    assert [type(part).__name__ for part in seen[0].parts] == ["TextPart", "QuotePart"]
    quote = seen[0].parts[1]
    assert [type(part).__name__ for part in quote.parts] == ["TextPart", "ImagePart"]


@pytest.mark.asyncio
async def test_history_failure_is_handled_without_legacy_retry(agent, monkeypatch):
    core_calls = []

    class Core:
        async def run(self, request, *, tools=(), progress_reporter=None):
            core_calls.append(request)
            return AgentResponse(text="must not run")

    class FailedHistory:
        def __init__(self, *args, **kwargs):
            pass

        async def load(self, query):
            raise RuntimeError("history unavailable")

        async def append(self, message):
            raise AssertionError("append must not run")

    monkeypatch.setattr(agent, "HyperBotCore", lambda *_args, **_kwargs: Core())
    monkeypatch.setattr(agent, "QqHistoryStore", FailedHistory)
    monkeypatch.setattr(agent.storage, "messages_db", SimpleNamespace())

    async def send_notice(*_args, **_kwargs):
        return DeliveryResult(attempted=1, sent=1)

    monkeypatch.setattr(agent, "send_messages", send_notice)

    result = await agent._run_qq_neutral(_context(agent), [])
    assert result is True
    assert core_calls == []


@pytest.mark.asyncio
async def test_delivery_failure_is_handled_without_retry(agent, monkeypatch):
    sent = []

    class Core:
        async def run(self, request, *, tools=(), progress_reporter=None):
            return AgentResponse(text="reply")

    async def send_messages(*args, **kwargs):
        sent.append((args, kwargs))
        return DeliveryResult(attempted=1, sent=0, errors=("transport_failed",))

    class Database:
        async def count_intervening_group_messages(self, **kwargs):
            return 5

        async def insert(self, **kwargs):
            raise AssertionError("history must not append after failed delivery")

    monkeypatch.setattr(agent, "HyperBotCore", lambda *_args, **_kwargs: Core())
    monkeypatch.setattr(agent, "send_messages", send_messages)
    monkeypatch.setattr(agent.storage, "messages_db", Database())

    result = await agent._run_qq_neutral(_context(agent), [])
    assert result is False
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_empty_success_response_is_not_persisted(agent, monkeypatch):
    sent = []

    class Core:
        async def run(self, request, *, tools=(), progress_reporter=None):
            return AgentResponse(text="")

    async def send_messages(*args, **kwargs):
        sent.append((args, kwargs))
        return DeliveryResult(attempted=1, sent=1)

    class Database:
        async def insert(self, **kwargs):
            raise AssertionError("empty response must not append history")

    monkeypatch.setattr(agent, "HyperBotCore", lambda *_args, **_kwargs: Core())
    monkeypatch.setattr(agent, "send_messages", send_messages)
    monkeypatch.setattr(agent.storage, "messages_db", Database())

    result = await agent._run_qq_neutral(_context(agent), [])
    assert result is False
    assert sent == []


@pytest.mark.asyncio
async def test_artifact_response_is_handled_without_legacy_retry(agent, monkeypatch):
    sent = []

    class Core:
        async def run(self, request, *, tools=(), progress_reporter=None):
            return AgentResponse(
                text="generated image",
                artifacts=(AgentArtifact(kind="image", data=b"image", mime_type="image/png"),),
            )

    async def send_messages(*args, **kwargs):
        sent.append((args, kwargs))
        return DeliveryResult(attempted=1, sent=1)

    async def send_artifacts(artifacts):
        sent.append(("artifacts", tuple(artifacts)))
        return DeliveryResult(attempted=1, sent=1)

    monkeypatch.setattr(agent, "HyperBotCore", lambda *_args, **_kwargs: Core())
    monkeypatch.setattr(agent, "send_messages", send_messages)
    monkeypatch.setattr("core.adapters.milky.message.send_artifacts", send_artifacts)

    class Database:
        async def insert(self, **kwargs):
            return None

    monkeypatch.setattr(agent.storage, "messages_db", Database())

    result = await agent._run_qq_neutral(_context(agent), [])
    assert result is True
    assert len(sent) == 2
    assert sent[0][0] == "artifacts"
    assert sent[1][0][2]["messages"][0].content == "generated image"


@pytest.mark.asyncio
async def test_qq_orchestrator_honors_configured_history_limit(agent, monkeypatch):
    seen = []

    class Core:
        async def run(self, request, *, tools=(), progress_reporter=None):
            assert progress_reporter is None
            seen.extend(item.content for item in request.history)
            return AgentResponse(text="done")

    class Database:
        async def insert(self, **kwargs):
            return None

    async def send(*args, **kwargs):
        return DeliveryResult(attempted=1, sent=1)

    monkeypatch.setattr(overrides(), "QUERY_MESSAGE_NUMBERS", 100)
    monkeypatch.setattr(agent, "HyperBotCore", lambda *_args: Core())
    monkeypatch.setattr(agent.storage, "messages_db", Database())
    monkeypatch.setattr(agent, "send_messages", send)
    history = [{"role": "user", "content": str(index)} for index in range(100)]
    assert await agent._run_qq_neutral(_context(agent), history)
    assert seen == [str(index) for index in range(100)]


@pytest.mark.asyncio
async def test_parallel_qq_policies_isolate_inherited_context(agent, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    from core.application.qq.group_turn import group_run
    from core.application.qq.private_turn import PrivateRun, private_run
    ready = asyncio.Barrier(2)
    seen = set()

    class Core:
        async def run(self, request, *, tools, progress_reporter=None):
            assert progress_reporter is None
            await asyncio.wait_for(ready.wait(), timeout=5)
            private, group = private_run.get(), group_run.get()
            if request.current.conversation.kind == "private":
                assert group is None and private is not None
                assert request.workspace_key == "dm-7"
            else:
                assert private is None and group is not None
                assert group.group_id == 100
                assert request.workspace_key == "group-100"
            seen.add(request.workspace_key)
            return AgentResponse(text="ok")

    sent = AsyncMock(return_value=DeliveryResult(attempted=1, sent=1))
    monkeypatch.setattr(agent, "HyperBotCore", lambda *_: Core())
    monkeypatch.setattr(agent, "send_messages", sent)
    monkeypatch.setattr(agent.storage, "messages_db", SimpleNamespace(insert=AsyncMock()))
    outer = PrivateRun("88")
    with private_run.set(outer):
        outcomes = await asyncio.gather(
            agent._run_qq_neutral(_context(agent, group_id=None), []),
            agent._run_qq_neutral(_context(agent), []),
        )
        assert private_run.get() is outer and group_run.get() is None
    assert outcomes == [True, True] and seen == {"dm-7", "group-100"}
    assert sent.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("group_id", [None, 100])
@pytest.mark.parametrize("mismatch", ["bot", "sender", "workspace"])
async def test_shared_qq_boundary_rejects_mismatches_before_routing(agent, group_id, mismatch):
    from unittest.mock import AsyncMock

    from core.application.qq.qq_conversation import conversation_for
    from core.concurrency import conversation_workspace_key
    from core.contracts import ConversationRef

    context = _context(agent, group_id=group_id)
    target = ConversationRef("qq", "86" if mismatch == "bot" else "42",
                             "group" if group_id else "private", str(group_id or "7"))
    core = AsyncMock()
    session = conversation_for(context, target, core, AsyncMock())
    request = SimpleNamespace(
        current=SimpleNamespace(conversation=target, sender=SimpleNamespace(id="8" if mismatch == "sender" else "7")),
        workspace_key="dm-8" if mismatch == "workspace" else conversation_workspace_key("7", group_id),
    )
    try:
        with pytest.raises(PermissionError):
            await session.run(request)
        core.run.assert_not_awaited()
    finally:
        await session.close()
