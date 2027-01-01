"""QQ input after transport parsing. Only the host inspects native events."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Protocol

from core.concurrency import conversation_workspace_key, run_serialized
from core.contracts import ConversationRef, GateDecision, InboundMessage, MessageRef
from core.contracts.message_envelope import EMPTY_MESSAGE_CONTEXT_MARKER

from .messages import QqMessageAdapter

if TYPE_CHECKING:
    from core.contracts.sessions import QqTurnContext

    from .session_admission import QqAdmission


class GroupChannel(Protocol):
    """Queue operations and state retained after releasing the native event."""

    addressed: bool
    decision: bool | None
    sources: set[str]

    def attach(self, admission: QqAdmission | None) -> None: ...
    async def run_queued(self, operation): ...


ACTIVE_TRIGGER_STRIP_CHARS = " \t\r\n:：,，.。!！?？~～…、/\\|[]()（）【】"


@dataclass(frozen=True, slots=True)
class QqSource:
    """Authenticated event facts that model-facing enrichment must never alter."""

    bot_id: str
    authored_text: str
    member_role: str | None = None
    to_me: bool = False


@dataclass(slots=True, kw_only=True)
class QqRequest:
    """Prepared QQ input plus transient scheduling state for one turn."""

    source: QqSource
    gate: GateDecision
    user_id: str
    user_name: str
    event_id: int
    group_id: int | None
    msg_time: int
    text: str
    quoted_images: list[bytes]
    images: list[bytes]
    videos: list[bytes]
    audio: list[bytes] = field(default_factory=list)
    recent_images: list[bytes] = field(default_factory=list)
    attachments: list[dict[str, object]] = field(default_factory=list)
    current_attachments: list[dict[str, object]] = field(default_factory=list)
    recent_attachments: list[dict[str, object]] = field(default_factory=list)
    user_nickname: str | None = None
    user_card: str | None = None
    reply_to: dict[str, object] | None = None
    reply_seq: int | None = None
    direct_mention: bool = False
    call_only: bool = False
    message_id: int | None = None
    admission: QqAdmission | None = None
    delivery_started: bool = False
    group_channel: GroupChannel | None = None
    group_delivery_key: str | None = None

    async def deliver(self, operation):
        # Private and unrouted turns already hold the full delivery lock.
        if self.group_delivery_key is None:
            return await operation()
        return await run_serialized(self.group_delivery_key, operation)

    @property
    def message_identity(self) -> dict[str, int]:
        return {"message_id": self.message_id} if self.message_id is not None else {}

    @property
    def workspace_key(self) -> str:
        return conversation_workspace_key(self.user_id, self.group_id)

    @property
    def admitted(self) -> bool:
        """A queued turn must still match the actor and message that reserved its slot."""
        if not self.gate.should_reply:
            return False
        if self.admission is None:
            # A legacy store may provide no persistent trigger.
            return True
        key = self.admission.key
        return (
            not self.admission.cancelled
            and self.admission.sequence in (None, self.event_id)
            and (str(key.bot_id), key.group_id, str(key.user_id)) == (self.source.bot_id, self.group_id, str(self.user_id))
        )

    @property
    def allow_silent_reply(self) -> bool:
        if self.group_id is None or self.direct_mention or self.call_only or self.source.to_me:
            return False
        return not (self.group_channel and self.group_channel.addressed)

    @property
    def task_text(self) -> str:
        """Only the sender's own message may select or answer a checkpoint."""
        text = self.source.authored_text
        prefix = getattr(self.group_channel, "wake_prefix", "") if self.group_id is not None else ""
        if prefix and text.startswith(prefix):
            return text.removeprefix(prefix).lstrip(ACTIVE_TRIGGER_STRIP_CHARS)
        return text


def _qq_reply_ref(context: QqRequest, conversation: ConversationRef) -> MessageRef | None:
    """Build an opaque reply reference without exposing the legacy payload."""

    message_id = None
    if isinstance(context.reply_to, dict):
        message_id = context.reply_to.get("message_id")
    if message_id is None:
        message_id = context.reply_seq
    if message_id is None:
        return None
    return MessageRef(platform="qq", conversation=conversation, message_id=str(message_id))


def _model_text(context: QqRequest) -> str:
    if context.call_only:
        return EMPTY_MESSAGE_CONTEXT_MARKER
    if context.text or not context.direct_mention:
        return context.text
    if context.images or context.audio or context.videos or context.attachments or context.reply_to or context.reply_seq:
        return context.text
    return EMPTY_MESSAGE_CONTEXT_MARKER


def eligible(context: QqRequest) -> bool:
    """Return whether the normalized QQ event contains an Agent turn.

    The reply gateway has already authorized the turn. Persisting an image can
    remove its text placeholder, so media and attachment payloads must also
    count as input here.
    """

    return bool(
        context.text.strip()
        or context.reply_seq is not None
        or context.reply_to
        or context.direct_mention
        or context.images
        or context.quoted_images
        or context.recent_images
        or context.audio
        or context.videos
        or context.attachments
        or context.current_attachments
        or context.recent_attachments
    )


def turn_trigger(context: QqRequest) -> dict[str, object]:
    trigger = {
        "message_id": str(context.event_id),
        "time_ms": context.msg_time,
        "sender": {"user_id": context.user_id, "display_name": context.user_name},
        "content": context.text[:8_000],
        "attachments": context.current_attachments[:12],
    }
    if context.reply_to:
        trigger["quote"] = {
            "message_id": context.reply_to.get("message_id"),
            "content": str(context.reply_to.get("content") or "")[:2_000],
        }
    elif context.reply_seq is not None:
        trigger["quote"] = {"message_id": str(context.reply_seq)}
    return trigger


def inbound_message(context: QqRequest, turn: QqTurnContext | None) -> InboundMessage:
    adapter = QqMessageAdapter(context.source.bot_id)
    conversation = adapter.conversation(group_id=context.group_id, user_id=context.user_id)
    trigger_id = context.message_id if turn is not None else None
    metadata = None if turn is None else {
        "qq_trigger_id": trigger_id,
        "qq_session_context": {
            "own_messages": turn.own_messages,
            "group_background": turn.group_background,
            "replies_delivered_after_trigger": turn.later_replies,
        },
    }
    return adapter.text_message(
        message_id=context.event_id,
        group_id=context.group_id,
        user_id=context.user_id,
        user_name=context.user_name,
        text=_model_text(context),
        created_at=datetime.fromtimestamp(context.msg_time / 1000, tz=UTC),
        role=context.source.member_role,
        mentions_agent=context.direct_mention,
        images=context.images,
        audio=context.audio,
        videos=context.videos,
        attachments=context.current_attachments or context.attachments,
        recent_images=context.recent_images,
        recent_attachments=context.recent_attachments,
        reply_to=_qq_reply_ref(context, conversation),
        quoted_payload=context.reply_to,
        quoted_images=context.quoted_images,
        metadata=metadata,
    )
