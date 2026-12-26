"""Translate platform-neutral requests and Pydantic AI turn results."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from utils.agent_protocol import (
    AgentArtifact,
    AgentRequest,
    AgentResponse,
    AudioPart,
    ChatMessage,
    FilePart,
    ImagePart,
    MentionPart,
    MessagePart,
    QuotePart,
    TextPart,
    VideoPart,
)
from utils.media import resolve_media, standard_media_block

from .message_envelope import AGENT_CONTEXT_SCHEMA
from .runtime_gateway import (
    AgentRuntimeMedia,
    AgentRuntimeRequest,
    HyperBotRuntime,
)
from .session_context import QQ_TRIGGER_ID_PREFIX

if TYPE_CHECKING:
    from .progress import ProgressReporter


def _part_text(part: MessagePart) -> str:
    """Return a bounded plain-text representation for text prompts."""

    if isinstance(part, TextPart):
        return part.text
    if isinstance(part, MentionPart):
        return f"@{part.display_name or part.participant_id}"
    if isinstance(part, QuotePart):
        quoted = "".join(_part_text(item) for item in part.parts)
        return f"[引用: {quoted}]" if quoted else "[引用消息]"
    if isinstance(part, FilePart):
        label = f"[文件: {part.name}]" if part.name else "[文件]"
        return f"{label} ({part.url})" if part.url else label
    if isinstance(part, (ImagePart, AudioPart, VideoPart)):
        label = type(part).__name__.removesuffix("Part").lower()
        return f"[{label}]"
    return ""


def _prompt_part_text(part: MessagePart) -> str:
    """Return only textual input for intent and capture hooks.

    Media is already represented by the structured message blocks and the
    runtime media fields.  Keeping ``prompt`` textual avoids appending a
    second ``[image]``/``[audio]``/``[video]`` marker when the runtime
    gateway forwards the neutral request.
    """

    if isinstance(part, (ImagePart, AudioPart, VideoPart)):
        return ""
    if isinstance(part, QuotePart):
        quoted = "".join(_prompt_part_text(item) for item in part.parts)
        return f"[引用: {quoted}]" if quoted else "[引用消息]"
    return _part_text(part)


def _prompt_text(parts: Sequence[MessagePart]) -> str:
    return "".join(_prompt_part_text(part) for part in parts)


def _part_block(part: MessagePart) -> object:
    """Translate one neutral part to a model content block."""

    if isinstance(part, TextPart):
        return {"type": "text", "text": part.text}
    if isinstance(part, MentionPart):
        return {"type": "text", "text": _part_text(part)}
    if isinstance(part, QuotePart):
        text = _part_text(part)
        return {"type": "text", "text": text}
    if isinstance(part, FilePart):
        return {"type": "text", "text": _part_text(part)}
    if isinstance(part, (ImagePart, AudioPart, VideoPart)):
        if part.data:
            kind = "image" if isinstance(part, ImagePart) else "audio" if isinstance(part, AudioPart) else "video"
            media = resolve_media(part.data, kind, declared_mime=part.mime_type, file_name=part.name)
            return standard_media_block(media)
        if part.url:
            return {"type": "text", "text": _part_text(part) + f" ({part.url})"}
        return {"type": "text", "text": _part_text(part)}
    return {"type": "text", "text": _part_text(part)}


def _part_blocks(part: MessagePart) -> list[object]:
    """Return model content blocks, expanding media nested in a quote.

    A quote is a message container rather than a media payload itself.  Keep
    its readable text in one block and expose any already downloaded media as
    sibling blocks so providers that support multimodal input can still see
    the quoted bytes.
    """

    if not isinstance(part, QuotePart):
        return [_part_block(part)]

    blocks: list[object] = []
    text = _part_text(part)
    if text:
        blocks.append({"type": "text", "text": text})
    for child in part.parts:
        if isinstance(child, (ImagePart, AudioPart, VideoPart)) and (child.data or child.url):
            blocks.extend(_part_blocks(child))
    return blocks or [{"type": "text", "text": "[引用消息]"}]


def _content_blocks(parts: Sequence[MessagePart]) -> list[object]:
    blocks: list[object] = []
    for part in parts:
        blocks.extend(_part_blocks(part))
    return blocks


def _iter_parts(parts: Sequence[MessagePart]):
    """Yield top-level parts and parts nested in quotes."""

    for part in parts:
        yield part
        if isinstance(part, QuotePart):
            yield from _iter_parts(part.parts)


def _content_for_message(content: object) -> object:
    if isinstance(content, str):
        return content
    if isinstance(content, (tuple, list)):
        return _content_blocks(content)
    return str(content or "")


def _history_message(message: ChatMessage) -> dict[str, Any]:
    result: dict[str, Any] = {
        "role": message.role,
        "content": _content_for_message(message.content),
    }
    if identifier := message.state_id or message.message_id:
        result["id"] = identifier
    return result


def _current_content(request: AgentRequest) -> list[object]:
    current = request.current
    context = {
        "schema": AGENT_CONTEXT_SCHEMA,
        "time": current.created_at.isoformat(),
        "message_id": current.message_id,
        "sender": {"user_id": current.sender.id, "display_name": current.sender.display_name},
        "chat": {
            "platform": current.conversation.platform,
            "type": current.conversation.kind,
            "id": current.conversation.conversation_id,
        },
        "directly_mentioned": current.mentions_agent,
    }
    if session_context := current.metadata.get("qq_session_context"):
        context["session"] = session_context
    return [
        {"type": "text", "text": json.dumps(context, ensure_ascii=False, separators=(",", ":"))},
        *_content_blocks(current.parts),
    ]


def _current_message(request: AgentRequest) -> dict[str, Any]:
    message: dict[str, Any] = {
        "role": "user",
        "content": _current_content(request),
    }
    if (current_id := request.current.metadata.get("qq_trigger_id")) is not None:
        message["id"] = f"{QQ_TRIGGER_ID_PREFIX}{current_id}"
    return message


def _current_media(request: AgentRequest) -> tuple[
    tuple[AgentRuntimeMedia, ...],
    tuple[AgentRuntimeMedia, ...],
    tuple[bytes, ...],
]:
    images: list[AgentRuntimeMedia] = []
    audio: list[AgentRuntimeMedia] = []
    videos: list[bytes] = []
    for part in _iter_parts(request.current.parts):
        if not isinstance(part, (ImagePart, AudioPart, VideoPart)) or not part.data:
            continue
        if isinstance(part, ImagePart):
            images.append(AgentRuntimeMedia("image", part.data, part.mime_type or "image/*"))
        elif isinstance(part, AudioPart):
            audio.append(AgentRuntimeMedia("audio", part.data, part.mime_type or "audio/*"))
        elif isinstance(part, VideoPart):
            videos.append(part.data)
    return tuple(images), tuple(audio), tuple(videos)


class HyperBotCore:
    """Implement the neutral ``AgentCore`` port using the Pydantic AI Harness."""

    def __init__(self, runtime: HyperBotRuntime | None = None) -> None:
        self._runtime = runtime or HyperBotRuntime()

    async def run(
        self,
        request: AgentRequest,
        *,
        tools: Sequence[object] = (),
        progress_reporter: ProgressReporter | None = None,
    ) -> AgentResponse:
        images, audio, videos = _current_media(request)
        messages = [_history_message(message) for message in request.history]
        messages.append(_current_message(request))
        sender = request.current.sender
        # The QQ adapter places the triggering text first. Later parts may be
        # attachment descriptions, prior media or the content of a quoted reply.
        parts = request.current.parts
        if request.current.conversation.platform in {"qq", "milky"}:
            parts = parts[:1]
        user_text = "\n".join(part.text for part in parts if isinstance(part, TextPart))
        # ``request_id`` identifies this single orchestration attempt and is
        # intentionally regenerated for every inbound message.  It must not
        # be used as the Harness session/thread ID, otherwise every turn is
        # placed in a fresh native session and any session-backed context is
        # lost.  The workspace key is the stable conversation scope assigned
        # by ConversationOrchestrator.
        session_id = request.workspace_key
        runtime_request = AgentRuntimeRequest(
            session_id=session_id or "",
            prompt=_prompt_text(request.current.parts),
            citation_request_text=user_text,
            images=images,
            audio=audio,
            messages=tuple(messages),
            user_id=sender.id,
            user_name=sender.display_name,
            allow_silent_reply=request.allow_silent_reply,
            image_inputs=tuple(item.data for item in images),
            audio_inputs=tuple(item.data for item in audio),
            video_inputs=videos,
            conversation=request.current.conversation,
            principal=sender,
            capabilities=request.capabilities,
            workspace_key=request.workspace_key,
            tool_overrides=tuple(tools),
        )
        result = await self._runtime.prompt(runtime_request, progress_reporter=progress_reporter)
        artifacts = tuple(
            AgentArtifact(
                kind=item.kind,
                data=item.data,
                mime_type=item.mime_type,
                name=item.name,
                url=item.url,
                path=item.path,
                caption=item.caption,
            )
            for item in result.artifacts
        )
        return AgentResponse(
            text=result.text,
            artifacts=artifacts,
            status=result.status,
            should_reply=result.status != "silent",
            run_id=result.run_id,
            usage=result.usage or {},
            citations=result.citations,
            error_code=result.error_code,
        )


__all__ = ["HyperBotCore"]
