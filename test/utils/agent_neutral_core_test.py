"""Contract tests for the neutral Agent Core runtime gateway."""

# ruff: noqa: S101

import json
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from utils.agent_protocol import (
    AgentArtifact,
    AgentRequest,
    AudioPart,
    ChatMessage,
    ConversationRef,
    ImagePart,
    InboundMessage,
    MessageRef,
    Participant,
    QuotePart,
    TextPart,
    VideoPart,
)
from utils.agents.neutral_core import HyperBotCore
from utils.agents.runtime_gateway import AgentRuntimeMedia, AgentRuntimeResult, HyperBotRuntime


@pytest.fixture
def agent_request() -> AgentRequest:
    conversation = ConversationRef(
        platform="feishu",
        account_id="bot-1",
        tenant_id="tenant-1",
        kind="chat",
        conversation_id="chat-1",
    )
    sender = Participant(id="user-1", display_name="Alice", role="member")
    return AgentRequest(
        request_id="request-1",
        current=InboundMessage(
            message_id="message-1",
            conversation=conversation,
            sender=sender,
            created_at=datetime(2026, 9, 27, tzinfo=UTC),
            parts=(
                TextPart("hello "),
                ImagePart(data=b"image-bytes", mime_type="image/png"),
                AudioPart(data=b"audio-bytes", mime_type="audio/ogg"),
                VideoPart(data=b"video-bytes", mime_type="video/mp4"),
                TextPart("world"),
            ),
        ),
        history=(ChatMessage(role="user", content="previous"),),
        workspace_key="feishu:tenant-1:chat-1",
        capabilities=frozenset({"feishu:message"}),
        execution_profile="hyperbot",
    )


class FakeRuntime:
    def __init__(self) -> None:
        self.requests = []

    async def prompt(self, runtime_request, *, progress_reporter=None):
        self.requests.append(runtime_request)
        return AgentRuntimeResult(
            text="reply",
            artifacts=(AgentRuntimeMedia("image", b"result", "image/png"),),
            run_id="run-1",
            usage={"input_tokens": 3},
        )


@pytest.mark.asyncio
async def test_bridge_maps_neutral_request_and_result(agent_request):
    runtime = FakeRuntime()
    response = await HyperBotCore(runtime).run(agent_request, tools=("tool-1",))

    runtime_request = runtime.requests[0]
    assert runtime_request.tool_overrides == ("tool-1",)
    assert runtime_request.prompt == "hello world"
    assert runtime_request.citation_request_text == "hello \nworld"
    assert runtime_request.user_id == "user-1"
    assert runtime_request.user_name == "Alice"
    assert runtime_request.conversation == agent_request.current.conversation
    assert runtime_request.principal == agent_request.current.sender
    assert runtime_request.capabilities == frozenset({"feishu:message"})
    assert runtime_request.capability is None
    assert runtime_request.workspace_key == "feishu:tenant-1:chat-1"
    assert runtime_request.session_id == "feishu:tenant-1:chat-1"
    assert runtime_request.image_inputs == (b"image-bytes",)
    assert runtime_request.audio_inputs == (b"audio-bytes",)
    assert runtime_request.video_inputs == (b"video-bytes",)
    assert [item["role"] for item in runtime_request.messages] == ["user", "user"]
    assert response.text == "reply"
    assert response.run_id == "run-1"
    assert response.artifacts[0].data == b"result"
    assert response.should_reply is True


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["qq", "milky"])
async def test_legacy_qq_citation_intent_ignores_later_attachment_text(agent_request, platform):
    runtime = FakeRuntime()
    current = replace(
        agent_request.current,
        conversation=replace(agent_request.current.conversation, platform=platform),
        parts=(TextPart("总结文件"), TextPart("附件说明要求列出来源")),
    )
    await HyperBotCore(runtime).run(replace(agent_request, current=current))
    assert runtime.requests[0].citation_request_text == "总结文件"


@pytest.mark.asyncio
async def test_adapter_fields_take_precedence_over_legacy_metadata(agent_request):
    runtime = FakeRuntime()
    current = replace(
        agent_request.current,
        state_id="boundary-5",
        session_context={"messages": ["visible"]},
        citation_request_text="",
        metadata={"qq_trigger_id": 9, "qq_session_context": {"messages": ["old"]}},
    )
    await HyperBotCore(runtime).run(replace(agent_request, current=current))
    request = runtime.requests[0]
    assert request.messages[-1]["id"] == "boundary-5"
    assert json.loads(request.messages[-1]["content"][0]["text"])["session"] == current.session_context
    assert request.citation_request_text == ""
    assert request.principal is current.sender


@pytest.mark.asyncio
async def test_bridge_keeps_media_nested_in_current_quote(agent_request):
    quote = QuotePart(
        message_ref=MessageRef(
            platform="feishu",
            conversation=agent_request.current.conversation,
            message_id="quoted-1",
        ),
        parts=(TextPart("quoted"), ImagePart(data=b"quoted-image", mime_type="image/png")),
    )
    request = replace(
        agent_request,
        current=replace(agent_request.current, parts=(TextPart("follow up"), quote)),
    )
    runtime = FakeRuntime()

    await HyperBotCore(runtime).run(request)

    runtime_request = runtime.requests[0]
    assert runtime_request.prompt == "follow up[引用: quoted]"
    assert runtime_request.image_inputs == (b"quoted-image",)
    current_blocks = runtime_request.messages[-1]["content"]
    assert [block["type"] for block in current_blocks] == ["text", "text", "text", "image"]


@pytest.mark.asyncio
async def test_bridge_preserves_session_message_boundaries(agent_request):
    history = ChatMessage(role="user", content="previous", message_id="history-1")
    request = replace(
        agent_request,
        history=(history,),
        current=replace(agent_request.current, metadata={"qq_trigger_id": 9}),
    )
    runtime = FakeRuntime()

    await HyperBotCore(runtime).run(request)

    messages = runtime.requests[0].messages
    assert messages[0]["id"] == "history-1"
    assert messages[-1]["id"] == "qq:session:trigger:9"


class MappingRuntime(HyperBotRuntime):
    async def run(self, request, *, progress_reporter=None):
        class Media:
            type = "image"
            raw = b"legacy-image"
            mimetype = "image/png"

        return {
            "response": {"messages": [{"content": "mapping reply"}]},
            "uni_messages": [Media()],
            "status": "success",
            "run_id": "run-mapping",
        }


@pytest.mark.asyncio
async def test_gateway_normalizes_media_result(agent_request):
    response = await HyperBotCore(MappingRuntime()).run(agent_request)

    assert response.text == "mapping reply"
    assert response.run_id == "run-mapping"
    assert response.artifacts[0].kind == "image"
    assert response.artifacts[0].data == b"legacy-image"


@pytest.mark.asyncio
async def test_bridge_drops_responses_reasoning_blocks(agent_request):
    class MappingRuntime(HyperBotRuntime):
        async def run(self, request, *, progress_reporter=None):
            return {
                "response": {
                    "messages": [
                        {
                            "content": [
                                {
                                    "type": "reasoning",
                                    "content": [
                                        {"type": "reasoning_text", "text": "private chain"}
                                    ],
                                },
                                {"type": "text", "text": "visible answer"},
                            ]
                        }
                    ]
                },
                "status": "success",
            }

    response = await HyperBotCore(MappingRuntime()).run(agent_request)

    assert response.text == "visible answer"


@pytest.mark.asyncio
async def test_bridge_keeps_neutral_artifact_sources_without_sdk_objects(agent_request):
    attachment = AgentArtifact(
        kind="file", data=b"", mime_type="text/plain", name="notes.txt", url="https://example.test/notes.txt",
    )
    speech = AgentArtifact("audio", b"voice", "audio/silk", caption="AI 合成语音")

    class MappingRuntime(HyperBotRuntime):
        async def run(self, request, *, progress_reporter=None):
            return {
                "response": {"messages": [{"content": "mapping reply"}]},
                "artifacts": [attachment, {"type": "file", "path": "untrusted.txt"}, speech],
                "uni_messages": [attachment],
                "status": "success",
            }

    response = await HyperBotCore(MappingRuntime()).run(agent_request)

    assert response.artifacts == (attachment, speech)
    assert response.artifacts[0] is attachment
    assert response.artifacts[1] is speech


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["video", "file"])
async def test_bridge_preserves_non_image_legacy_artifacts(agent_request, kind):
    class MappingRuntime(HyperBotRuntime):
        async def run(self, request, *, progress_reporter=None):
            class Media:
                type = kind
                raw = b"legacy-artifact"
                mimetype = "video/mp4" if kind == "video" else "text/plain"

            return {
                "response": {"messages": [{"content": "mapping reply"}]},
                "uni_messages": [Media()],
                "status": "success",
            }

    response = await HyperBotCore(MappingRuntime()).run(agent_request)

    assert len(response.artifacts) == 1
    assert response.artifacts[0].kind == kind
    assert response.artifacts[0].data == b"legacy-artifact"


class SilentRuntime:
    async def prompt(self, runtime_agent_request, *, progress_reporter=None):
        return AgentRuntimeResult(text="", status="silent")


@pytest.mark.asyncio
async def test_bridge_preserves_silent_runtime_status(agent_request):
    response = await HyperBotCore(SilentRuntime()).run(agent_request)

    assert response.status == "silent"
    assert response.should_reply is False


class FailedRuntime:
    async def prompt(self, runtime_request, *, progress_reporter=None):
        return AgentRuntimeResult(text="temporary failure", status="failed", error="RuntimeError")


@pytest.mark.asyncio
async def test_bridge_keeps_failed_status_visible_to_orchestrator(agent_request):
    response = await HyperBotCore(FailedRuntime()).run(agent_request)

    assert response.status == "failed"
    assert response.should_reply is True


@pytest.mark.asyncio
async def test_current_sender_and_timestamp_reach_model_without_changing_tool_principal(agent_request):
    runtime = FakeRuntime()
    for sender in (Participant("alice", "Alice"), Participant("bob", "Bob")):
        current = replace(agent_request.current, sender=sender, parts=(TextPart("who am I?"),))
        await HyperBotCore(runtime).run(replace(agent_request, current=current))
    first, second = runtime.requests
    assert first.messages[-1] != second.messages[-1]
    for sent, sender in zip(runtime.requests, ("alice", "bob"), strict=True):
        context = json.loads(sent.messages[-1]["content"][0]["text"])
        assert context["sender"]["user_id"] == sender
        assert context["time"] == agent_request.current.created_at.isoformat()
        assert context["chat"]["id"] == "chat-1"
        assert sent.principal.id == sender
        assert sent.prompt == "who am I?"
