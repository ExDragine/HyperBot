"""Map normalized QQ payloads and persisted envelopes onto application messages."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from core.contracts import (
    AudioPart,
    ChatMessage,
    ConversationRef,
    FilePart,
    ImagePart,
    InboundMessage,
    MessageRef,
    Participant,
    QuotePart,
    TextPart,
    VideoPart,
)
from core.contracts.message_envelope import session_fields

QQ_PLATFORMS = frozenset({"qq", "milky"})
_SHANGHAI = ZoneInfo("Asia/Shanghai")


class QqMessageAdapter:
    """Normalize the small identity/message subset needed by the Agent port.

    Native Milky event parsing remains in ``handlers.py`` for now.  This
    adapter owns the conversion after parsing, so the QQ entry point can
    construct an :class:`InboundMessage` without importing handler internals.
    """

    def __init__(self, account_id: str | int) -> None:
        self.account_id = str(account_id)

    def conversation(
        self,
        *,
        group_id: str | int | None,
        user_id: str | int,
    ) -> ConversationRef:
        return ConversationRef(
            platform="qq",
            account_id=self.account_id,
            kind="group" if group_id is not None else "private",
            conversation_id=str(group_id if group_id is not None else user_id),
        )

    @staticmethod
    def participant(
        *,
        user_id: str | int,
        user_name: str,
        role: str | None = None,
    ) -> Participant:
        return Participant(id=str(user_id), display_name=user_name, role=role)

    def text_message(
        self,
        *,
        message_id: str | int,
        group_id: str | int | None,
        user_id: str | int,
        user_name: str,
        text: str,
        created_at: datetime,
        role: str | None = None,
        mentions_agent: bool = False,
        images: Sequence[bytes] = (),
        audio: Sequence[bytes] = (),
        videos: Sequence[bytes] = (),
        attachments: Sequence[Mapping[str, object]] = (),
        recent_images: Sequence[bytes] = (),
        recent_attachments: Sequence[Mapping[str, object]] = (),
        reply_to: MessageRef | None = None,
        quoted_payload: Mapping[str, object] | None = None,
        quoted_images: Sequence[bytes] = (),
        metadata: Mapping[str, object] | None = None,
    ) -> InboundMessage:
        """Create a normalized QQ message from already downloaded payloads."""

        conversation = self.conversation(group_id=group_id, user_id=user_id)
        sender = self.participant(user_id=user_id, user_name=user_name, role=role)
        parts = [TextPart(text)]
        parts.extend(ImagePart(data=data) for data in images)
        parts.extend(AudioPart(data=data) for data in audio)
        parts.extend(VideoPart(data=data) for data in videos)
        parts.extend(self._file_parts(attachments))
        if recent_images or recent_attachments:
            parts.append(TextPart("[以下媒体来自用户刚才发送的历史消息]"))
            parts.extend(ImagePart(data=data) for data in recent_images)
            parts.extend(self._file_parts(recent_attachments))
        if quote := self.quote_part(
            quoted_payload,
            conversation=conversation,
            reply_to=reply_to,
            images=quoted_images,
        ):
            parts.append(quote)
        state_id, session_context = session_fields(metadata or {})
        return InboundMessage(
            message_id=str(message_id),
            conversation=conversation,
            sender=sender,
            created_at=created_at,
            parts=tuple(parts),
            reply_to=reply_to,
            mentions_agent=mentions_agent,
            metadata=dict(metadata or {}),
            state_id=state_id,
            session_context=session_context,
            citation_request_text=text,
        )

    @staticmethod
    def _file_parts(attachments: Sequence[Mapping[str, object]]) -> list[TextPart | FilePart]:
        """Keep durable media references separate from already inlined bytes."""

        parts: list[TextPart | FilePart] = []
        for item in attachments:
            if not isinstance(item, Mapping):
                continue
            kind = str(item.get("kind", "")).lower()
            if kind not in {"file", "image", "audio", "video"}:
                continue
            path = item.get("path")
            name = item.get("file_name") or item.get("name")
            if path is None and name is None:
                continue
            if kind != "file":
                reference = {"kind": kind}
                if name is not None:
                    reference["file_name"] = str(name)
                if path is not None:
                    reference["path"] = str(path)
                parts.append(TextPart(json.dumps({"attachment": reference}, ensure_ascii=False)))
                continue
            parts.append(
                FilePart(
                    url=None if path is None else str(path),
                    name=None if name is None else str(name),
                    mime_type=str(item["mime_type"]) if item.get("mime_type") else None,
                )
            )
        return parts

    @staticmethod
    def quote_part(
        payload: Mapping[str, object] | None,
        *,
        conversation: ConversationRef,
        reply_to: MessageRef | None = None,
        images: Sequence[bytes] = (),
    ) -> QuotePart | None:
        """Convert the legacy reply snapshot into a neutral quote value."""

        payload = payload if isinstance(payload, Mapping) else {}
        message_id = payload.get("message_id")
        message_ref = reply_to
        if message_ref is None and message_id is not None:
            message_ref = MessageRef(
                platform="qq",
                conversation=conversation,
                message_id=str(message_id),
            )
        quote_parts = []
        content = payload.get("content")
        if isinstance(content, str) and content.strip():
            quote_parts.append(TextPart(content.strip()))
        quote_parts.extend(ImagePart(data=data) for data in images if data)
        attachments = payload.get("attachments")
        if isinstance(attachments, Sequence) and not isinstance(attachments, (str, bytes, bytearray)):
            for item in attachments:
                if not isinstance(item, Mapping):
                    continue
                path = item.get("path")
                name = item.get("file_name") or item.get("name")
                if path is None and name is None:
                    continue
                quote_parts.append(
                    FilePart(
                        url=None if path is None else str(path),
                        name=None if name is None else str(name),
                        mime_type=str(item["mime_type"]) if item.get("mime_type") else None,
                    )
                )
        if not quote_parts and message_ref is None:
            return None
        if not quote_parts:
            quote_parts.append(TextPart("[引用消息]"))
        return QuotePart(message_ref=message_ref, parts=tuple(quote_parts))

    def chat_message(
        self,
        item: object,
        *,
        conversation: ConversationRef | None = None,
    ) -> ChatMessage:
        """Convert one legacy QQ context/history row to a neutral message.

        ``MessageDatabase.prepare_message`` returns dictionaries whose
        ``content`` is a serialized ``hyperbot.qq_message.v1`` envelope.  We
        keep that serialized value as the message content so the existing
        model prompt remains byte-for-byte compatible, while exposing parsed
        identity and timestamp fields on the neutral object for new adapters.
        """

        return _as_chat_message(item, conversation)

    def chat_messages(
        self,
        items: Sequence[object],
        *,
        conversation: ConversationRef | None = None,
    ) -> tuple[ChatMessage, ...]:
        """Convert a history snapshot without importing database classes."""

        return tuple(self.chat_message(item, conversation=conversation) for item in items)


def _qq_conversation(conversation: ConversationRef) -> tuple[int | None, int]:
    """Convert the opaque QQ conversation ID at the adapter boundary."""
    if conversation.platform.lower() not in QQ_PLATFORMS:
        raise ValueError(f"QQ facade cannot handle platform {conversation.platform!r}")
    try:
        conversation_id = int(conversation.conversation_id)
    except (TypeError, ValueError) as exc:
        raise ValueError("QQ conversation IDs must be numeric") from exc
    kind = conversation.kind.lower()
    if kind in {"group", "guild_group"}:
        return conversation_id, conversation_id
    if kind in {"direct", "private", "user"}:
        return None, conversation_id
    raise ValueError(f"unsupported QQ conversation kind {conversation.kind!r}")


def _qq_account_id(conversation: ConversationRef) -> int | None:
    try:
        return int(conversation.account_id)
    except (TypeError, ValueError):
        return None


def _content_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, tuple):
        return "".join(part.text if isinstance(part, TextPart) else f"[{type(part).__name__}]" for part in content)
    return str(content or "")


def _coerce_datetime(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if isinstance(value, (int, float)):
        timestamp = float(value)
        if abs(timestamp) > 10_000_000_000:
            timestamp /= 1000
        try:
            return datetime.fromtimestamp(timestamp, tz=UTC)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str) and value.strip():
        candidate = value.strip().replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(candidate)
        except ValueError:
            return None
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=_SHANGHAI)
    return None


def _json_mapping(value: object) -> Mapping[str, object] | None:
    if not isinstance(value, str) or not value.lstrip().startswith("{"):
        return None
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, Mapping) else None


def _as_sender(value: object, *, role: str) -> Participant | None:
    if not isinstance(value, Mapping):
        return None
    user_id = value.get("user_id", value.get("id"))
    display_name = value.get("display_name", value.get("name", value.get("nickname")))
    if user_id is None and display_name is None:
        return None
    return Participant(
        id=str(user_id or ""),
        display_name=str(display_name or user_id or "Unknown"),
        role=str(value.get("role") or role),
    )


def _normalize_role(value: object) -> str:
    role = str(value or "user").lower()
    return {"bot": "assistant"}.get(role, role)


def _as_chat_message(item: object, conversation: ConversationRef | None = None) -> ChatMessage:
    if isinstance(item, ChatMessage):
        if conversation is None or item.conversation == conversation:
            return item
        return ChatMessage(
            role=item.role,
            content=item.content,
            message_id=item.message_id,
            conversation=conversation,
            sender=item.sender,
            created_at=item.created_at,
            metadata=item.metadata,
            state_id=item.state_id,
        )
    if isinstance(item, Mapping):
        state_id = item.get("state_id", item.get("id"))
        role = _normalize_role(item.get("role", "user"))
        content = item.get("content", "")
        message_id = item.get("message_id", item.get("id"))
        metadata = item.get("metadata", {})
        created_at = item.get("created_at", item.get("time"))
        sender_value = item.get("sender")
    else:
        state_id = getattr(item, "state_id", None) or getattr(item, "id", None)
        role = _normalize_role(getattr(item, "role", "user"))
        content = getattr(item, "content", "")
        message_id = getattr(item, "message_id", getattr(item, "id", None))
        metadata = getattr(item, "metadata", {})
        created_at = getattr(item, "created_at", getattr(item, "time", None))
        sender_value = getattr(item, "sender", None)

    payload = _json_mapping(content)
    if payload is not None:
        role = _normalize_role(payload.get("role", role))
        message_id = payload.get("message_id", message_id)
        created_at = payload.get("time", created_at)
        sender_value = payload.get("sender", sender_value)
        if isinstance(metadata, Mapping):
            metadata = {**metadata, "qq_payload": dict(payload)}
    if not isinstance(content, (str, tuple)):
        content = _content_text(content)
    if not isinstance(metadata, Mapping):
        metadata = {}
    return ChatMessage(
        role=role,
        content=content,
        message_id=None if message_id is None else str(message_id),
        conversation=conversation,
        sender=_as_sender(sender_value, role=role),
        created_at=_coerce_datetime(created_at),
        metadata=metadata,
        state_id=None if state_id is None else str(state_id),
    )
