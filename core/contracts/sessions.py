"""QQ storage ports for admission, cancellation and delivery settlement."""

from dataclasses import dataclass
from typing import Protocol

from .models import ChatMessage


@dataclass(frozen=True, slots=True)
class QqSessionKey:
    bot_id: int
    group_id: int | None
    user_id: int


@dataclass(frozen=True, slots=True)
class QqTurnContext:
    history: list[ChatMessage]
    own_messages: list[dict[str, object]]
    group_background: list[dict[str, object]]
    later_replies: list[dict[str, int]]
    source_sequences: frozenset[str] = frozenset()
    hide_quote: bool = False


@dataclass(frozen=True, slots=True)
class MessageInsertResult:
    message_id: int
    time: int
    inserted: bool
    resume_ingress: bool = False


def platform_message_key(*, msg_id, user_id, group_id, bot_user_id, source_type="message") -> str | None:
    """Build the live platform-event deduplication key independently of migrations."""
    if msg_id is None or source_type != "message":
        return None
    scope = f"group:{group_id}" if group_id is not None else f"dm:{user_id}"
    return f"milky:{bot_user_id or 0}:{scope}:{msg_id}"


class SessionStore(Protocol):
    async def enqueue(self, key: QqSessionKey, trigger_id: int) -> bool: ...
    async def interrupt(self, trigger_id: int | None = None) -> None: ...
    async def start(
        self, key: QqSessionKey, trigger_id: int, trigger_time: int, current: dict[str, object], *, limit: int,
    ) -> QqTurnContext: ...
    async def record_confirmation(self, trigger_id: int, sequences: set[str], success: bool) -> None: ...
    async def finish_confirmation(self, trigger_id: int) -> None: ...
    async def begin_delivery(self, trigger_id: int) -> None: ...
    async def silent(self, trigger_id: int) -> None: ...
    async def finish_without_text(self, trigger_id: int, delivery_status: str, delivered_at: int) -> None: ...


class LifecycleStore(Protocol):
    async def cancel_ingress(self, platform_key: str) -> None: ...
    async def finish_ingress(self, platform_key: str) -> None: ...
    async def recalled(self, bot_id: int, group_id: int, sequences) -> set[str]: ...
    async def permits(self, bot_id: int, group_id: int, user_id: int, message_id: int, sequence: int) -> bool: ...
    async def permits_checkpoint(self, bot_id: int, group_id: int, user_id: int, trigger_id: int, sequences) -> bool: ...


class ConversationStore(Protocol):
    @property
    def qq_sessions(self) -> SessionStore: ...
    @property
    def qq_lifecycle(self) -> LifecycleStore: ...

    async def insert(
        self, *, time: int, msg_id: int, user_id: int, group_id: int | None, user_name: str,
        role: str, content: str, raw_segments_json: str, normalized_version: int, normalized_status: str,
        user_nickname: str | None, user_card: str | None, sender_user_id: int, bot_user_id: int,
        directly_mentions_bot: bool, track_qq_ingress: bool,
    ) -> MessageInsertResult: ...

    async def finalize_message_context(
        self, *, time: int, message_id: int | None, reply_context_json: str | None,
    ) -> None: ...

    async def count_intervening_group_messages(
        self, *, group_id: int, bot_user_id: int, user_id: int, after_time: int, after_message_id: int | None, limit: int,
    ) -> int: ...
