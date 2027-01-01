# ruff: noqa: S101

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, call

import pytest

from core.adapters.milky.attachments import StagedMessageFile
from core.contracts import AgentArtifact
from core.contracts.delivery import DeliveryResult
from core.contracts.transcript import TurnMessage
from core.runtime.runtime_gateway import HyperBotRuntime
from test.configuration import overrides


def _context(agent):
    return agent.AgentRequestContext(
        event=cast(Any, SimpleNamespace(self_id="1")),
        user_id="2",
        user_name="user",
        event_id=3,
        group_id=4,
        msg_time=5,
        text="question",
        quoted_images=[],
        images=[],
        videos=[],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("group_id", [4, None])
async def test_delivered_reply_can_be_quoted_as_original_text(monkeypatch, group_id):
    import nonebot

    monkeypatch.setattr(nonebot, "require", lambda *_args, **_kwargs: None)
    from core.adapters.milky.reply_context import build_reply_context
    from core.infrastructure import database as db_module
    from core.infrastructure.database import MessageDatabase
    from plugins.agent import handlers as agent

    monkeypatch.setattr(db_module, "DATABASE_FILE", "sqlite://")
    database = MessageDatabase()
    original = "| 原始 Markdown | 数值 |\n| --- | --- |\n| [图片] 是说明文字 | 42 |"

    class Cognitive:
        async def chat_agent(self, *_args, **_kwargs):
            return {"response": {"messages": [original]}, "artifacts": []}

    async def send(*_args):
        return DeliveryResult(attempted=1, sent=1, message_ids=(900,))

    async def reject(*_args, **_kwargs):
        raise AssertionError("stored assistant source must not fetch or read rendered media")

    monkeypatch.setattr(agent, "prompt_runtime", HyperBotRuntime(Cognitive()))
    monkeypatch.setattr(agent.storage, "messages_db", database)
    monkeypatch.setattr(agent, "send_messages", send)
    event = SimpleNamespace(self_id="1", data=SimpleNamespace(
        peer_id=2, message_scene="group" if group_id is not None else "friend",
    ))
    context = replace(_context(agent), group_id=group_id, event=cast(Any, event))
    assert await agent._process_agent_request(context)
    monkeypatch.setattr(database, "select_image_attachments_by_msg_time", reject)
    for load_images in (False, True):
        payload, images = await build_reply_context(
            SimpleNamespace(get_message=reject), cast(Any, event), 900, group_id, database,
            load_images=load_images,
        )
        assert payload is not None
        assert payload["content"] == original
        assert payload["sender"]["role"] == "assistant"
        assert payload["sender"]["user_id"] == "1"
        assert images == []


@pytest.mark.asyncio
@pytest.mark.parametrize("delivered", [True, False])
async def test_history_only_records_delivered_response_after_send(monkeypatch, delivered):
    import nonebot

    monkeypatch.setattr(nonebot, "require", lambda *_args, **_kwargs: None)
    from plugins.agent import handlers as agent

    calls = []

    class Cognitive:
        async def chat_agent(self, *_args, **_kwargs):
            return {"response": {"messages": ["answer"]}, "artifacts": []}

    class Database:
        async def insert(self, **kwargs):
            calls.append(("store", kwargs["content"]))

    async def send(*_args):
        calls.append(("send", "answer"))
        return DeliveryResult(attempted=1, sent=1) if delivered else DeliveryResult(attempted=1, errors=("fail",))

    monkeypatch.setattr(agent, "prompt_runtime", HyperBotRuntime(Cognitive()))
    monkeypatch.setattr(agent.storage, "messages_db", Database())
    monkeypatch.setattr(agent, "send_messages", send)
    context = _context(agent)

    assert await agent._process_agent_request(context) is delivered
    assert calls == ([("send", "answer"), ("store", "answer")] if delivered else [("send", "answer")])


@pytest.mark.asyncio
@pytest.mark.parametrize(("request_text", "links_delivered", "show_sources"), [
    ("帮我核实这件事", True, False), ("请标注来源", True, True), ("请标注来源", False, True),
])
async def test_qq_native_web_references_are_delivered_as_plain_text(monkeypatch, request_text, links_delivered, show_sources):
    import nonebot

    monkeypatch.setattr(nonebot, "require", lambda *_args, **_kwargs: None)
    from plugins.agent import handlers as agent

    calls = []
    source = "https://example.com/page?a=1&b=2"
    first_claim = f"事实。([example.com]({source}))"
    body = f"{first_claim}还有事实。"

    class Cognitive:
        async def chat_agent(self, *_args, **_kwargs):
            return {"response": {"messages": [TurnMessage(role="assistant", content=[
                {"type": "reasoning", "text": "private"},
                {"type": "text", "text": body, "annotations": [
                    {"type": "url_citation", "end_index": len(first_claim), "title": "出处", "url": source},
                    {"type": "citation", "end_index": len(body), "title": "出处", "url": source},
                    {"type": "file_citation", "url": "https://example.com/file"},
                    {"type": "url_citation", "url": "file:///citation.txt"},
                ]},
            ])]}}

    class Database:
        async def insert(self, **kwargs):
            calls.append(("store", kwargs["content"]))

    async def body_sender(_group, _reply, response):
        calls.append(("body", response["messages"][0].content))
        return DeliveryResult(attempted=1, sent=1, message_ids=(900,))

    async def sources_sender(text):
        calls.append(("links", text))
        return DeliveryResult(attempted=1, sent=1, message_ids=(901,)) if links_delivered else DeliveryResult(attempted=1)

    monkeypatch.setattr(agent, "prompt_runtime", HyperBotRuntime(Cognitive()))
    monkeypatch.setattr(agent.storage, "messages_db", Database())
    monkeypatch.setattr(agent, "send_messages", body_sender)
    monkeypatch.setattr("core.adapters.milky.message.send_plain_message", sources_sender)

    context = replace(_context(agent), text=request_text, reply_to={"content": "请标注来源"})
    assert await agent._process_agent_request(context) is links_delivered
    expected = "事实。〔1〕还有事实。〔1〕" if show_sources else "事实。还有事实。"
    sources_sent = [("links", f"来源\n〔1〕出处\n{source}")] if show_sources else []
    assert calls == [("body", expected), *sources_sent, ("store", expected)]


@pytest.mark.asyncio
async def test_artifact_only_failure_is_not_retried_or_persisted(monkeypatch):
    import nonebot

    monkeypatch.setattr(nonebot, "require", lambda *_args, **_kwargs: None)
    from plugins.agent import handlers as agent

    sent = []

    class Cognitive:
        async def chat_agent(self, *_args, **_kwargs):
            return {
                "response": {"messages": []},
                "artifacts": [AgentArtifact(kind="image", data=b"artifact", mime_type="image/png")],
            }

    stored = []
    class Database:
        async def insert(self, **kwargs):
            stored.append(kwargs["content"])

    async def send_artifacts(_artifacts):
        return DeliveryResult(attempted=1, errors=("RuntimeError",))

    async def send_messages(*_args, **_kwargs):
        sent.append("unexpected text")
        return DeliveryResult(attempted=1, sent=1)

    monkeypatch.setattr(agent, "prompt_runtime", HyperBotRuntime(Cognitive()))
    monkeypatch.setattr(agent.storage, "messages_db", Database())
    monkeypatch.setattr("core.adapters.milky.message.send_artifacts", send_artifacts)
    monkeypatch.setattr(agent, "send_messages", send_messages)

    assert await agent._process_agent_request(_context(agent)) is False
    assert sent == []
    assert stored == []


@pytest.mark.asyncio
async def test_duplicate_event_stops_before_gateway_and_media_download(monkeypatch):
    import nonebot

    monkeypatch.setattr(nonebot, "require", lambda *_args, **_kwargs: None)
    from plugins.agent import handlers as agent

    class Finished(Exception):
        pass

    class Database:
        async def insert(self, **_kwargs):
            return SimpleNamespace(message_id=7, time=8, inserted=False)

    async def finish():
        raise Finished

    async def reject(*_args, **_kwargs):
        raise AssertionError("duplicate event must not query history, download, or execute")

    monkeypatch.setattr(agent.storage, "messages_db", Database())
    monkeypatch.setattr(agent.common, "finish", finish)
    monkeypatch.setattr(agent, "message_gateway", reject)
    monkeypatch.setattr(agent, "download_media", reject)
    monkeypatch.setattr(overrides(), "AGENT_MODULE_ENABLED", True)
    event = SimpleNamespace(
        self_id="1",
        get_user_id=lambda: "2",
        is_tome=lambda: True,
        data=SimpleNamespace(
            message_seq=3,
            group=SimpleNamespace(group_id=4),
            friend=None,
            group_member=SimpleNamespace(nickname="user", card=""),
            segments=[
                {"type": "text", "data": {"text": "question"}},
                {"type": "image", "data": {"temp_url": "https://example.com/image"}},
            ],
        ),
    )

    with pytest.raises(Finished):
        await agent.handle_common(cast(Any, SimpleNamespace(self_id="1")), cast(Any, event))


@pytest.mark.asyncio
async def test_unrouted_group_turns_keep_exclusive_delivery_queue(monkeypatch):
    import nonebot

    monkeypatch.setattr(nonebot, "require", lambda *_args, **_kwargs: None)
    from plugins.agent import handlers as agent

    entered = asyncio.Event()
    release = asyncio.Event()
    calls = []

    class Bot:
        async def send_group_message_reaction(self, *, group_id, message_seq, reaction, is_add):
            assert group_id == 4
            assert reaction == "32"
            calls.append(("add" if is_add else "remove", message_seq))

    async def process(context, _history):
        calls.append(("process", context.event_id))
        if context.user_id == "2":
            entered.set()
            await release.wait()

    monkeypatch.setattr(agent, "_process_agent_request", process)

    async def run(context):
        await agent._run_agent_turn(
            bot=Bot(),
            context=context,
            history_messages=[],
            previous_reply_payload=None,
            original_text=context.text,
        )

    monkeypatch.setattr(agent.storage, "messages_db", SimpleNamespace())
    first = asyncio.create_task(run(_context(agent)))
    await asyncio.wait_for(entered.wait(), timeout=5)
    second = asyncio.create_task(run(replace(_context(agent), user_id="3", event_id=4)))
    try:
        await asyncio.sleep(0)
        assert calls == [("add", 3), ("process", 3)]
    finally:
        release.set()
        await asyncio.gather(first, second)
    assert calls == [
        ("add", 3),
        ("process", 3),
        ("remove", 3),
        ("add", 4),
        ("process", 4),
        ("remove", 4),
    ]


@pytest.mark.asyncio
async def test_delivery_queue_timeout_never_starts_expired_request(monkeypatch):
    import nonebot

    monkeypatch.setattr(nonebot, "require", lambda *_args, **_kwargs: None)
    from plugins.agent import handlers as agent

    locked = asyncio.Event()
    release = asyncio.Event()
    notices = []

    async def block():
        locked.set()
        await release.wait()

    async def process(*_args):
        raise AssertionError("expired queued request must not execute")

    async def send(_group_id, _event_id, response):
        notices.append(agent.outgoing_message_content(response["messages"][-1]))
        return DeliveryResult(attempted=1, sent=1)

    monkeypatch.setattr(agent, "_process_agent_request", process)
    monkeypatch.setattr(agent, "send_messages", send)
    monkeypatch.setattr(overrides(), "AGENT_JOB_TIMEOUT_SECONDS", 0.01)
    reaction = AsyncMock()
    bot = SimpleNamespace(send_group_message_reaction=reaction)
    holder = asyncio.create_task(agent.run_serialized("delivery:group-4", block))
    await locked.wait()
    try:
        await agent._process_queued_agent_request(_context(agent), [], bot=bot)
    finally:
        release.set()
        await holder

    assert notices == ["等待处理超时，本轮请求尚未开始，请稍后重试。"]
    reaction.assert_not_called()


@pytest.mark.asyncio
async def test_private_queue_has_its_own_deadline_through_delivery_lock(monkeypatch):
    from plugins.agent import handlers as agent

    context = replace(_context(agent), group_id=None)
    started = []
    send = AsyncMock(return_value=DeliveryResult(attempted=1, sent=1))

    async def process(ctx, _history):
        # Execution has a fresh budget and can outlive the queue limit.
        await asyncio.sleep(0.08)
        started.append(ctx)
        return True

    monkeypatch.setattr(agent, "_process_agent_request", process)
    monkeypatch.setattr(agent, "send_messages", send)
    monkeypatch.setattr(overrides(), "PRIVATE_QUEUE_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(overrides(), "AGENT_JOB_TIMEOUT_SECONDS", 10)
    key = f"delivery:{agent._agent_workspace_key(context.user_id, None)}"
    await agent.run_serialized(key, lambda: agent._process_queued_agent_request(context, [], bot=object()))
    assert not started and "等待处理超时" in str(send.await_args)
    await agent._process_queued_agent_request(context, [], bot=object())
    assert started == [context]
    assert send.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("group_id", [4, None])
async def test_processing_deadline_cancels_work_and_releases_delivery_lock(monkeypatch, group_id):
    import nonebot

    monkeypatch.setattr(nonebot, "require", lambda *_args, **_kwargs: None)
    from plugins.agent import handlers as agent

    cancelled = asyncio.Event()
    notices = []

    async def process(*_args):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async def send(_group_id, _event_id, response):
        notices.append(agent.outgoing_message_content(response["messages"][-1]))
        return DeliveryResult(attempted=1, sent=1)

    monkeypatch.setattr(agent, "_process_agent_request", process)
    monkeypatch.setattr(agent, "send_messages", send)
    monkeypatch.setattr(overrides(), "AGENT_JOB_TIMEOUT_SECONDS", 0.01)

    context = replace(_context(agent), group_id=group_id)
    reaction = AsyncMock()
    await agent._process_queued_agent_request(context, [], bot=SimpleNamespace(send_group_message_reaction=reaction))

    assert cancelled.is_set()
    assert notices == ["本轮处理超时，请稍后重试。"]
    if group_id is None:
        reaction.assert_not_called()
    else:
        assert reaction.await_args_list == [
            call(group_id=group_id, message_seq=3, reaction="32", is_add=True),
            call(group_id=group_id, message_seq=3, reaction="32", is_add=False),
        ]
    delivery_key = f"delivery:{agent._agent_workspace_key(context.user_id, group_id)}"
    assert (
        await agent.run_serialized(delivery_key, lambda: asyncio.sleep(0, result="released"), timeout=0.1)
        == "released"
    )


@pytest.mark.asyncio
async def test_reaction_api_failure_does_not_interrupt_processing(monkeypatch):
    import nonebot

    monkeypatch.setattr(nonebot, "require", lambda *_args, **_kwargs: None)
    from plugins.agent import handlers as agent

    context = _context(agent)
    process = AsyncMock(return_value=True)
    reaction = AsyncMock(side_effect=RuntimeError("reaction API unavailable"))
    monkeypatch.setattr(agent, "_process_agent_request", process)

    await agent._process_queued_agent_request(context, [], bot=SimpleNamespace(send_group_message_reaction=reaction))

    process.assert_awaited_once_with(context, [])
    assert reaction.await_count == 2


@pytest.mark.asyncio
async def test_slow_reaction_cleanup_does_not_send_timeout_after_delivery(monkeypatch):
    import nonebot

    monkeypatch.setattr(nonebot, "require", lambda *_args, **_kwargs: None)
    from plugins.agent import handlers as agent

    cleaned_up = asyncio.Event()

    async def react(*, is_add, **_kwargs):
        if not is_add:
            await asyncio.sleep(0.03)
            cleaned_up.set()

    notice = AsyncMock()
    monkeypatch.setattr(agent, "_process_agent_request", AsyncMock(return_value=True))
    monkeypatch.setattr(agent, "send_messages", notice)
    monkeypatch.setattr(overrides(), "AGENT_JOB_TIMEOUT_SECONDS", 0.01)

    await agent._process_queued_agent_request(_context(agent), [], bot=SimpleNamespace(send_group_message_reaction=react))

    assert cleaned_up.is_set()
    notice.assert_not_called()


@pytest.mark.asyncio
async def test_asset_collection_cancellation_cleans_completed_files(monkeypatch, tmp_path):
    import nonebot

    monkeypatch.setattr(nonebot, "require", lambda *_args, **_kwargs: None)
    from plugins.agent import handlers as agent

    downloaded = asyncio.Event()
    media_cancelled = asyncio.Event()
    path = tmp_path / "unindexed.txt"

    async def files():
        path.write_bytes(b"file")
        downloaded.set()
        return [StagedMessageFile(file_name=path.name, file_size=4, virtual_path="/memory/file", local_path=path)]

    async def media():
        try:
            await asyncio.Event().wait()
        finally:
            media_cancelled.set()

    task = asyncio.create_task(agent._collect_incoming_assets(media(), files()))
    await downloaded.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert media_cancelled.is_set()
    assert not path.exists()
