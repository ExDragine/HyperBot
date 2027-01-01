"""A group view of public QQ turns. Text stays in the existing message rows."""

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from sqlalchemy import ForeignKey, Index, Integer, exists, select
from sqlalchemy.orm import Mapped, Session, aliased, mapped_column

from core.contracts import ChatMessage
from core.infrastructure.database.base import Base

from .models import Message
from .qq_lifecycle import QqGroupReplyRef, QqIngress, QqRecall, group_boundaries, recall_key, visible_qq_message

RECENT_WINDOW_MS = 5 * 60_000
MAX_RECENT_EXCHANGES = 2
_TEXT_LIMIT = 2000

if TYPE_CHECKING:
    from core.contracts.sessions import QqSessionKey


class QqGroupExchange(Base, kw_only=True):
    __tablename__ = "qq_group_exchanges"
    __table_args__ = (Index("ix_qq_group_recent", "bot_id", "group_id", "delivered_at_ms", "trigger_id"),)

    trigger_id: Mapped[int] = mapped_column(Integer, ForeignKey("qq_session_turns.trigger_message_id", ondelete="CASCADE"), primary_key=True)
    bot_id: Mapped[int] = mapped_column()
    group_id: Mapped[int] = mapped_column()
    reply_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("message.id", ondelete="SET NULL"), default=None)
    delivered_at_ms: Mapped[int | None] = mapped_column(default=None)


def link_group_reply(session: Session, trigger_id: int, reply: Message, delivered_at: int, sequences) -> None:
    exchange = session.get(QqGroupExchange, trigger_id)
    if exchange is None or reply.msg_id is None:
        return
    if (reply.bot_user_id, reply.group_id) != (exchange.bot_id, exchange.group_id):
        raise ValueError("QQ group reply belongs to a different conversation")
    refs = {str(seq) for seq in sequences} if sequences is not None else {str(reply.msg_id)}
    if str(reply.msg_id) not in refs or any(not seq.isascii() or not seq.isdecimal() for seq in refs):
        return
    exchange.reply_id = reply.id
    exchange.delivered_at_ms = delivered_at
    session.add_all(QqGroupReplyRef(platform_key=recall_key(exchange.bot_id, exchange.group_id, seq),
                                    trigger_id=trigger_id) for seq in refs)


@dataclass(frozen=True, slots=True)
class GroupExchange:
    trigger_id: int
    sources: frozenset[str]
    message: ChatMessage


def _exchange_message(question: Message, reply: Message, delivered_at: int, quoted) -> ChatMessage:
    def part(row: Message):
        content = row.content
        if quoted and str(row.msg_id) == str(quoted.get("message_id")) and quoted.get("content") == content:
            content = "[见当前消息的引用]"
        elif len(content) > _TEXT_LIMIT:
            content = content[:_TEXT_LIMIT - 1] + "…"
        return {"message_id": str(row.msg_id), "content": content, "time_ms": row.time}

    payload = {
        "source": "qq_group_exchange", "selection": "quote" if quoted else "recent",
        "sender": {"user_id": str(question.sender_user_id), "display_name": question.user_name},
        "question": part(question), "reply": part(reply), "delivered_at_ms": delivered_at,
    }
    return ChatMessage(role="user", content=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                       state_id=f"qq:group:turn:{question.id}")


def select_group_exchanges(session: Session, key: QqSessionKey, trigger_id: int, trigger_time: int,
                           quote, limit: int) -> tuple[list[GroupExchange], bool]:
    """Return bounded, chronological exchanges and whether the current quote must be hidden."""
    if key.group_id is None:
        return [], False
    boundaries = group_boundaries(session, key.bot_id, key.group_id, key.user_id)
    floor = max((item.message_floor for item in boundaries), default=0)
    if any(not item.active for item in boundaries):
        return [], bool(quote)
    reply = aliased(Message)
    recalled_part = exists().where(QqGroupReplyRef.trigger_id == QqGroupExchange.trigger_id,
                                   QqRecall.platform_key == QqGroupReplyRef.platform_key)
    query = (
        select(Message, reply, QqGroupExchange.delivered_at_ms).select_from(QqGroupExchange)
        .join(Message, Message.id == QqGroupExchange.trigger_id).join(reply, reply.id == QqGroupExchange.reply_id)
        .where(QqGroupExchange.bot_id == key.bot_id, QqGroupExchange.group_id == key.group_id,
               QqGroupExchange.trigger_id > floor, QqGroupExchange.trigger_id < trigger_id,
               reply.id < trigger_id, QqGroupExchange.delivered_at_ms < trigger_time, visible_qq_message(),
               ~recalled_part, ~exists().where(QqIngress.platform_key == Message.platform_key, QqIngress.cancelled))
    )
    if quote is not None:
        sequence = quote.get("message_id")
        if sequence is None:
            return [], bool(boundaries)
        platform_key = recall_key(key.bot_id, key.group_id, sequence)
        reference = session.get(QqGroupReplyRef, platform_key)
        raw = session.scalars(select(Message).where(Message.platform_key == platform_key)).first()
        target = reference.trigger_id if reference else (raw.id if raw else None)
        cancelled = session.get(QqIngress, platform_key)
        if session.get(QqRecall, platform_key) or (cancelled and cancelled.cancelled):
            return [], True
        if target is None or target <= floor:
            return [], bool(boundaries or target is not None)
        if raw and (
            raw.time > trigger_time
            or (boundaries and raw.time < max(item.event_time for item in boundaries) * 1000)
        ):
            return [], True
        query = query.where(QqGroupExchange.trigger_id == target)
    else:
        query = (query.where(QqGroupExchange.delivered_at_ms >= trigger_time - RECENT_WINDOW_MS)
                 .order_by(QqGroupExchange.delivered_at_ms.desc(), QqGroupExchange.trigger_id.desc())
                 .limit(min(limit, MAX_RECENT_EXCHANGES)))
    rows = session.execute(query).all()
    if quote is not None and not rows:
        # A normal QQ quote still has its own visible snapshot. A linked composite answer
        # can contain withdrawn text from a different receipt, so withhold its snapshot.
        return [], reference is not None
    exchanges = []
    for question, answer, delivered_at in reversed(rows):
        refs = session.scalars(select(QqGroupReplyRef.platform_key).where(QqGroupReplyRef.trigger_id == question.id)).all()
        sources = frozenset([str(question.msg_id), *(ref.rsplit(":", 1)[-1] for ref in refs)])
        exchanges.append(GroupExchange(question.persisted_id, sources, _exchange_message(question, answer, cast(int, delivered_at), quote)))
    return exchanges, False
