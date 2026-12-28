"""A prepared QQ turn can use the application ports without a matcher or Milky event."""

# ruff: noqa: S101

from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest

from plugins.agent.qq_orchestration import QqTurnService
from plugins.agent.qq_request import QqRequest, QqSource, inbound_message
from utils.agent_protocol import AgentRequest, AgentResponse, DeliveryReceipt, DeliveryStatus, GateDecision, TextPart

pytestmark = pytest.mark.asyncio


def _request(group_id, *, permitted=True):
    return QqRequest(
        source=QqSource("42", "本人原文", member_role="member" if group_id else None),
        gate=GateDecision(permitted, reason="qq_gateway"),
        user_id="7", user_name="Alice", event_id=9, group_id=group_id, msg_time=1_000,
        text="本人原文\n文档识别结果", images=[], quoted_images=[], videos=[],
        reply_to={"message_id": "8", "content": "继续任务 abcdef"},
    )


@pytest.mark.parametrize("group_id", [None, 100])
async def test_prepared_turn_binds_author_and_commits_only_confirmed_text(group_id):
    from plugins.agent.qq_conversation import conversation_for
    from utils.agents.qq_turn import current_turn

    context = _request(group_id)
    events = []

    class Core:
        async def run(self, request, *, tools=(), progress_reporter=None):
            scope = current_turn("7", group_id)
            events.append(("run", scope.input_text, request.execution_profile, request.allow_silent_reply))
            assert request.current.parts[0] == TextPart(context.text)
            assert request.current.conversation.account_id == "42"
            assert tools == ("qq-tool",) and progress_reporter is None
            return AgentResponse(text="原始文本")

    class Delivery:
        async def send(self, target, response):
            events.append(("send", current_turn("7", group_id), response.text))
            return DeliveryReceipt(DeliveryStatus.DELIVERED, delivered_text="确认送达的文本")

    class History:
        async def load(self, query):
            events.append(("load", query.limit))
            return []

        async def append(self, message):
            events.append(("append", message.content))
            return message

    tools = Mock()
    tools.tools.return_value = ("qq-tool",)
    notice, claim = AsyncMock(), AsyncMock()
    service = QqTurnService(database=Mock(), send_text=notice, open_session=conversation_for, claim_warning=claim)
    assert await service.run(context, None, core=Core(), history=History(), delivery=Delivery(), tools=tools, history_limit=5)
    assert events == [
        ("load", 5),
        ("run", "本人原文", "qq", group_id is not None),
        ("send", None, "原始文本"),
        ("append", "确认送达的文本"),
    ]
    tools.tools.assert_called_once_with(frozenset({"platform:qq", "qq:tools"}))
    claim.assert_not_awaited()
    notice.assert_not_awaited()
    assert current_turn("7", group_id) is None


@pytest.mark.parametrize("reason", ["gate", "actor", "group", "bot", "sequence", "cancelled"])
async def test_rejected_or_mismatched_turn_cannot_queue_or_restart(reason):
    from plugins.agent.session_admission import QqAdmission
    from utils.database.qq_sessions import QqSessionKey

    context = _request(100, permitted=reason != "gate")
    key = QqSessionKey(43 if reason == "bot" else 42, 101 if reason == "group" else 100, 8 if reason == "actor" else 7)
    context.admission = QqAdmission(key, 10 if reason == "sequence" else 9, task=None, cancelled=reason == "cancelled")
    database, open_session = Mock(), Mock()
    service = QqTurnService(database=database, send_text=AsyncMock(), open_session=open_session, claim_warning=AsyncMock())
    execute, react, serialize = AsyncMock(), AsyncMock(), AsyncMock()
    await service.queue(
        context, execute, reaction=react, serialize=serialize, job_timeout=5, private_queue_timeout=None,
    )
    assert not await service.process(context, [], history_limit=5, run=execute)
    assert not await service.run(
        context, None, core=AsyncMock(), history=AsyncMock(), delivery=AsyncMock(), tools=Mock(), history_limit=5,
    )
    serialize.assert_not_awaited()
    react.assert_not_awaited()
    execute.assert_not_awaited()
    open_session.assert_not_called()
    database.assert_not_called()


@pytest.mark.parametrize("changed", ["profile", "addressed", "role", "message_id"])
async def test_proactive_group_cannot_change_its_authorization(changed):
    from plugins.agent.qq_conversation import conversation_for

    context = _request(100)
    message = inbound_message(context, None)
    if changed == "role":
        message = replace(message, sender=replace(message.sender, role="owner"))
    if changed == "message_id":
        message = replace(message, message_id="99")
    core = AsyncMock()
    session = conversation_for(context, message.conversation, core, AsyncMock())
    request = AgentRequest(
        request_id="1", current=message, history=(), workspace_key=context.workspace_key,
        capabilities=frozenset({"platform:qq", "qq:tools"}),
        execution_profile="scheduled-task" if changed == "profile" else "qq",
        allow_silent_reply=changed != "addressed",
    )
    try:
        with pytest.raises(PermissionError):
            await session.run(request)
        core.run.assert_not_awaited()
    finally:
        await session.close()
