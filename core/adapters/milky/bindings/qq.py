"""Small QQ facades around the existing Milky implementations.

The facades deliberately accept injected callables and objects.  This keeps
the neutral Agent ports independent from NoneBot and lets tests (and future
platform entry points) exercise the boundary without constructing a Milky
event.  The default text sender is resolved lazily, so
importing this module never registers a plugin or opens a database.
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from typing import TypedDict

from core.application.qq.messages import (
    QqMessageAdapter,
    _as_chat_message,
    _content_text,
    _qq_account_id,
    _qq_conversation,
)
from core.contracts import (
    AgentArtifact,
    AgentResponse,
    ChatMessage,
    ConversationRef,
    DeliveryReceipt,
    DeliveryStatus,
    GateDecision,
    HistoryQuery,
    InboundMessage,
    MessageRef,
    WebCitation,
)


class QqHistoryStore:
    """Adapt the existing ``MessageDatabase`` to :class:`HistoryStore`.

    ``database`` only needs ``prepare_message`` and ``insert``.  Supplying
    ``loader``/``appender`` is supported for isolated tests and for staged
    migrations where the database implementation is not yet available.
    """

    def __init__(
        self,
        database: object | None = None,
        *,
        loader: Callable[[HistoryQuery], Awaitable[Sequence[object]] | Sequence[object]] | None = None,
        appender: Callable[[ChatMessage], Awaitable[object] | object] | None = None,
        session_trigger_id: int | None = None,
    ) -> None:
        if database is None and loader is None and appender is None:
            raise ValueError("QqHistoryStore requires database or injected callbacks")
        self.database = database
        self._loader = loader
        self._appender = appender
        self._session_trigger_id = session_trigger_id

    async def load(self, query: HistoryQuery) -> list[ChatMessage]:
        if query.limit <= 0:
            return []
        group_id, user_id = _qq_conversation(query.conversation)
        if self._loader is not None:
            records = self._loader(query)
            if inspect.isawaitable(records):
                records = await records
        else:
            prepare = getattr(self.database, "prepare_message", None)
            if not callable(prepare):
                raise TypeError("QqHistoryStore database must provide prepare_message")
            before_time = int(query.before.timestamp() * 1000) if query.before else None
            records = await prepare(
                user_id=user_id if group_id is None else None,
                group_id=group_id,
                query_numbers=query.limit,
                before_time=before_time,
                bot_user_id=_qq_account_id(query.conversation),
            )
        messages = [_as_chat_message(record, query.conversation) for record in records]
        if self._session_trigger_id is not None:
            # Session turns are already bounded by trigger ID, including later delivery of prior turns.
            return messages
        if query.before is not None:
            messages = [
                message
                for message in messages
                if message.created_at is None or message.created_at < query.before
            ]
        return messages[-query.limit :]

    async def append(self, message: ChatMessage) -> ChatMessage | None:
        if self._appender is not None:
            result = self._appender(message)
            if inspect.isawaitable(result):
                result = await result
            return result if isinstance(result, ChatMessage) else None
        if message.conversation is None:
            raise ValueError("QQ history messages require a conversation")
        insert = getattr(self.database, "insert", None)
        if not callable(insert):
            raise TypeError("QqHistoryStore database must provide insert")
        group_id, user_id = _qq_conversation(message.conversation)
        account_id = _qq_account_id(message.conversation)
        sender = message.sender
        sender_id = sender.id if sender is not None else (
            str(account_id) if account_id is not None else message.conversation.conversation_id
        )
        try:
            db_user_id = int(sender_id)
        except (TypeError, ValueError) as exc:
            raise ValueError("QQ message senders must have numeric IDs") from exc
        if message.role == "assistant":
            if group_id is not None and account_id is not None:
                db_user_id = account_id
            elif group_id is None:
                db_user_id = user_id
        try:
            msg_id = int(message.message_id) if message.message_id is not None else None
        except (TypeError, ValueError):
            msg_id = None
        session_fields = {
            "session_trigger_id": self._session_trigger_id,
            "delivery_status": message.metadata["delivery_status"],
            "text_sequences": message.metadata.get("text_message_ids"),
        } if self._session_trigger_id is not None else {}
        result = await insert(
            time=int(message.created_at.timestamp() * 1000) if message.created_at else 0,
            msg_id=msg_id,
            user_id=db_user_id,
            group_id=group_id,
            user_name=sender.display_name if sender is not None else "Assistant",
            role=message.role,
            content=_content_text(message.content),
            bot_user_id=account_id,
            sender_user_id=account_id if message.role == "assistant" else db_user_id,
            normalized_status="complete",
            **session_fields,
        )
        return _persisted_message(message, account_id, result)


def _persisted_message(message: ChatMessage, account_id: int | None, result: object) -> ChatMessage | None:
    database_id = getattr(result, "message_id", None)
    if account_id is not None and isinstance(database_id, int) and not isinstance(database_id, bool):
        return replace(message, state_id=f"qq:{account_id}:message:{database_id}")
    return None


def _message_refs(target: ConversationRef, result: object) -> tuple[MessageRef, ...]:
    if isinstance(result, Mapping):
        refs = result.get("message_ids", result.get("messageIds", ()))
        if not refs:
            one = result.get("message_id", result.get("messageId"))
            refs = () if one is None else (one,)
    else:
        refs = getattr(result, "message_ids", ()) or ()
        if not refs:
            one = getattr(result, "message_id", None)
            refs = () if one is None else (one,)
    if isinstance(refs, (str, bytes, bytearray)):
        refs = (refs,)
    return tuple(MessageRef(platform="qq", conversation=target, message_id=str(item)) for item in refs)


def _legacy_receipt(target: ConversationRef, result: object) -> DeliveryReceipt:
    """Map a sender result to a neutral receipt.

    ``QqDelivery`` accepts injected senders, so the result contract is wider
    than the production one: built-in senders return :class:`DeliveryResult`,
    while a test double or an integration may return a receipt, a bool or a
    mapping with ``successful``/``errors``/``message_ids`` keys.
    """
    if isinstance(result, DeliveryReceipt):
        return result
    if isinstance(result, bool):
        return DeliveryReceipt(DeliveryStatus.DELIVERED if result else DeliveryStatus.FAILED)
    if isinstance(result, Mapping):
        status = str(result.get("status", result.get("delivery_status", ""))).lower()
        if status in {"delivered", "success", "sent"}:
            return DeliveryReceipt(DeliveryStatus.DELIVERED, _message_refs(target, result))
        successful = result.get("successful", result.get("success", result.get("ok")))
    else:
        successful = getattr(result, "successful", None)
    if successful is True:
        return DeliveryReceipt(DeliveryStatus.DELIVERED, _message_refs(target, result))
    raw_errors = result.get("errors", result.get("error", ())) if isinstance(result, Mapping) else getattr(result, "errors", ())
    if isinstance(raw_errors, (str, bytes, bytearray)):
        raw_errors = (raw_errors,)
    errors = tuple(str(error) for error in (raw_errors or ()))
    sent = result.get("sent", 0) if isinstance(result, Mapping) else getattr(result, "sent", 0)
    uncertain = result.get("uncertain") if isinstance(result, Mapping) else getattr(result, "uncertain", False)
    status = DeliveryStatus.PARTIAL if isinstance(sent, int) and sent > 0 else (
        DeliveryStatus.UNKNOWN if uncertain else DeliveryStatus.FAILED
    )
    return DeliveryReceipt(status, _message_refs(target, result), errors or ("delivery_failed",))


class _MediaSource(TypedDict, total=False):
    raw: bytes
    url: str
    path: str
    mimetype: str


def _media_source(artifact: AgentArtifact) -> _MediaSource:
    source: _MediaSource = {}
    if artifact.data:
        source["raw"] = artifact.data
    elif artifact.url:
        source["url"] = artifact.url
    elif artifact.path:
        source["path"] = artifact.path
    else:
        raise ValueError("empty_artifact")
    if artifact.mime_type:
        source["mimetype"] = artifact.mime_type
    return source


def qq_artifact_messages(artifacts: Sequence[AgentArtifact]):
    """Build native QQ messages from neutral artifacts at the adapter edge."""

    from core.adapters.milky.alconna import UniMessage

    messages = []
    media_builder = {"image": UniMessage.image, "audio": UniMessage.audio, "video": UniMessage.video}
    for artifact in artifacts:
        if artifact.caption:
            messages.append(UniMessage.text(artifact.caption))
        if artifact.kind == "emoji":
            if not isinstance(artifact.emoji_id, str) or not artifact.emoji_id.strip():
                raise ValueError("empty_emoji_id")
            messages.append(UniMessage.emoji(id=artifact.emoji_id))
            continue

        source = _media_source(artifact)
        if build_media := media_builder.get(artifact.kind):
            messages.append(build_media(**source))
        elif artifact.kind == "file":
            messages.append(UniMessage.file(**source, name=artifact.name) if artifact.name else UniMessage.file(**source))
        else:
            raise ValueError("unsupported_artifact")
    return messages


async def send_qq_artifacts(_target: ConversationRef, artifacts: Sequence[AgentArtifact]):
    """Convert neutral artifacts at the QQ boundary and use legacy delivery."""

    from core.adapters.milky.message import send_artifacts
    from core.contracts.delivery import DeliveryResult

    try:
        messages = qq_artifact_messages(artifacts)
    except ValueError as exc:
        return DeliveryResult(attempted=1, errors=(str(exc),))
    return await send_artifacts(messages)


class QqDelivery:
    """Deliver neutral responses through the existing QQ sender.

    ``text_sender`` receives ``(ConversationRef, text)``.  ``artifact_sender``
    can be injected by a staged caller.  The default sender performs the
    neutral ``AgentArtifact`` → ``UniMessage`` conversion at the QQ boundary.
    """

    def __init__(
        self,
        *,
        text_sender: Callable[[ConversationRef, str], Awaitable[object]] | None = None,
        artifact_sender: Callable[[ConversationRef, Sequence[AgentArtifact]], Awaitable[object]] | None = None,
    ) -> None:
        self._text_sender = text_sender
        self._artifact_sender = artifact_sender

    async def _send_text(self, target: ConversationRef, text: str) -> DeliveryReceipt:
        sender = self._text_sender
        if sender is None:
            from core.adapters.milky.message import send_messages

            group_id, _ = _qq_conversation(target)
            result = await send_messages(group_id, None, {"messages": [text]})
        else:
            result = sender(target, text)
            if inspect.isawaitable(result):
                result = await result
        return _legacy_receipt(target, result)

    @staticmethod
    async def _send_citations(target: ConversationRef, citations: Sequence[WebCitation]) -> list[DeliveryReceipt]:
        from core.adapters.milky.message import send_plain_message

        receipts = []
        lines = ["来源"]
        for number, citation in enumerate(citations, 1):
            line = f"〔{number}〕{citation.title}\n{citation.url}" if citation.title else f"〔{number}〕{citation.url}"
            if len("\n".join([*lines, line])) > 1800:
                result = await send_plain_message("\n".join(lines))
                receipts.append(_legacy_receipt(target, result))
                lines = ["来源"]
            lines.append(line)
        result = await send_plain_message("\n".join(lines))
        receipts.append(_legacy_receipt(target, result))
        return receipts

    async def send(self, target: ConversationRef, response: AgentResponse) -> DeliveryReceipt:
        _qq_conversation(target)
        if not response.should_reply:
            return DeliveryReceipt(DeliveryStatus.DELIVERED)
        receipts: list[DeliveryReceipt] = []
        text_receipt: DeliveryReceipt | None = None
        if response.artifacts:
            try:
                sender = self._artifact_sender or send_qq_artifacts
                result = sender(target, response.artifacts)
                if inspect.isawaitable(result):
                    result = await result
                receipts.append(_legacy_receipt(target, result))
            except Exception as exc:
                receipts.append(DeliveryReceipt(DeliveryStatus.FAILED, errors=(type(exc).__name__,)))
        if response.text.strip():
            try:
                text_receipt = await self._send_text(target, response.text)
                receipts.append(text_receipt)
            except Exception as exc:
                text_receipt = DeliveryReceipt(DeliveryStatus.FAILED, errors=(type(exc).__name__,))
                receipts.append(text_receipt)
        if response.citations and text_receipt is not None and text_receipt.status == DeliveryStatus.DELIVERED:
            try:
                receipts.extend(await self._send_citations(target, response.citations))
            except Exception as exc:
                receipts.append(DeliveryReceipt(DeliveryStatus.FAILED, errors=(type(exc).__name__,)))
        return self._combine_receipts(receipts, text_receipt, response.text)

    @staticmethod
    def _combine_receipts(
        receipts: Sequence[DeliveryReceipt], text_receipt: DeliveryReceipt | None, text: str,
    ) -> DeliveryReceipt:
        if not receipts:
            return DeliveryReceipt(DeliveryStatus.DELIVERED)
        statuses = {receipt.status for receipt in receipts}
        if statuses == {DeliveryStatus.DELIVERED}:
            status = DeliveryStatus.DELIVERED
        elif DeliveryStatus.PARTIAL in statuses or DeliveryStatus.DELIVERED in statuses:
            status = DeliveryStatus.PARTIAL
        elif DeliveryStatus.UNKNOWN in statuses:
            status = DeliveryStatus.UNKNOWN
        else:
            status = DeliveryStatus.FAILED
        return DeliveryReceipt(
            status=status,
            message_refs=tuple(ref for receipt in receipts for ref in receipt.message_refs),
            errors=tuple(error for receipt in receipts for error in receipt.errors),
            delivered_text=text
            if text_receipt is not None and text_receipt.status == DeliveryStatus.DELIVERED else None,
            text_message_refs=text_receipt.message_refs if text_receipt is not None else (),
        )


class QqReplyPolicy:
    """Wrap a QQ gate callback while keeping the Agent side platform-neutral."""

    def __init__(
        self,
        decide_callback: Callable[[InboundMessage, Sequence[ChatMessage]], Awaitable[GateDecision | bool]] | None = None,
    ) -> None:
        self._decide_callback = decide_callback

    async def decide(self, message: InboundMessage, history: Sequence[ChatMessage]) -> GateDecision:
        if self._decide_callback is not None:
            result = await self._decide_callback(message, history)
            if isinstance(result, GateDecision):
                return result
            return GateDecision(bool(result), reason="injected_callback")
        return GateDecision(message.mentions_agent, reason="mentions_agent" if message.mentions_agent else "not_mentioned")


__all__ = [
    "QqDelivery",
    "QqHistoryStore",
    "QqMessageAdapter",
    "QqReplyPolicy",
    "qq_artifact_messages",
    "send_qq_artifacts",
]
