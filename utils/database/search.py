"""Full-text and LIKE message search over the persisted message table."""

import logging

from sqlalchemy import Engine, column, func, literal_column, table, text
from sqlmodel import Session, col, desc, select

from .engine import _run_database
from .fts import MESSAGE_FTS_MIN_QUERY_LENGTH, _fts_query
from .models import MESSAGE_SOURCE_TYPE_NORMAL, Message, MessageSearchResult
from .qq_lifecycle import visible_qq_message

logger = logging.getLogger(__name__)


class _MessageSearchMixin:
    """Search methods mixed into :class:`MessageDatabase`."""

    engine: Engine

    @staticmethod
    def _like_pattern(value: str) -> str:
        escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return f"%{escaped}%"

    @staticmethod
    def _bot_scope_conditions(bot_user_id: int | None):
        return [Message.bot_user_id == bot_user_id] if bot_user_id is not None else []

    def _can_use_fts(self, content_query: str | None) -> bool:
        if not content_query or len(content_query.strip()) < MESSAGE_FTS_MIN_QUERY_LENGTH:
            return False
        with self.engine.connect() as conn:
            return (
                conn.execute(
                    text("SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'message_fts' LIMIT 1")
                ).first()
                is not None
            )

    def _search_messages_fts_details(
        self,
        session: Session,
        *,
        group_id: int | None,
        user_id: int | None,
        content_query: str,
        target_user_id: int | None,
        target_user_name: str | None,
        msg_id: int | None,
        start_time: int | None,
        end_time: int | None,
        role: str | None,
        limit: int,
        offset: int,
        sort: str,
        bot_user_id: int | None = None,
    ) -> list[MessageSearchResult]:
        if group_id is None and (user_id is None or target_user_id not in (None, user_id)):
            return []

        # Scope the matched rows before ranking/pagination, exactly as for LIKE.
        fts = table("message_fts", column("rowid"))
        index = literal_column("message_fts")
        score = func.bm25(index).label("score")
        snippet = func.snippet(index, 0, "[", "]", "…", 12)
        statement = (
            select(Message, score, snippet)
            .join(fts, col(Message.id) == fts.c.rowid)
            .where(
                index.match(_fts_query(content_query)),
                Message.source_type == MESSAGE_SOURCE_TYPE_NORMAL,
                Message.group_id == group_id,
                visible_qq_message(),
                *self._bot_scope_conditions(bot_user_id),
            )
        )
        sender = user_id if group_id is None else target_user_id
        if sender is not None:
            statement = statement.where(Message.user_id == sender)
        if target_user_name:
            statement = statement.where(col(Message.user_name).like(self._like_pattern(target_user_name), escape="\\"))
        if msg_id is not None:
            statement = statement.where(Message.msg_id == msg_id)
        if start_time is not None:
            statement = statement.where(Message.time >= start_time)
        if end_time is not None:
            statement = statement.where(Message.time <= end_time)
        if role is not None:
            statement = statement.where(Message.role == role)
        if sort == "relevance":
            statement = statement.order_by(score)
        statement = (
            statement.order_by(desc(Message.time), desc(Message.id))
            .limit(max(1, min(limit, 500)))
            .offset(max(0, min(offset, 5000)))
        )
        return [
            MessageSearchResult(message=message, score=float(rank), snippet=excerpt)
            for message, rank, excerpt in session.exec(statement)
        ]

    def _search_messages_fts(self, session: Session, **kwargs) -> list[Message]:
        return [result.message for result in self._search_messages_fts_details(session, **kwargs)]

    async def search_messages(  # noqa: C901
        self,
        *,
        group_id: int | None,
        user_id: int | None,
        content_query: str | None = None,
        target_user_id: int | None = None,
        target_user_name: str | None = None,
        msg_id: int | None = None,
        start_time: int | None = None,
        end_time: int | None = None,
        role: str | None = None,
        limit: int = 50,
        offset: int = 0,
        sort: str = "time",
        bot_user_id: int | None = None,
    ) -> list[Message]:
        def _do():  # noqa: C901
            with Session(self.engine) as session:
                if self._can_use_fts(content_query):
                    try:
                        return self._search_messages_fts(
                            session,
                            group_id=group_id,
                            user_id=user_id,
                            content_query=content_query or "",
                            target_user_id=target_user_id,
                            target_user_name=target_user_name,
                            msg_id=msg_id,
                            start_time=start_time,
                            end_time=end_time,
                            role=role,
                            limit=limit,
                            offset=offset,
                            sort=sort,
                            bot_user_id=bot_user_id,
                        )
                    except Exception as exc:
                        logger.warning("FTS5 message search failed; falling back to LIKE: %s: %s", type(exc).__name__, exc)

                statement = select(Message).where(
                    Message.source_type == MESSAGE_SOURCE_TYPE_NORMAL,
                    visible_qq_message(),
                    *self._bot_scope_conditions(bot_user_id),
                )
                if group_id is None:
                    if user_id is None:
                        return []
                    statement = statement.where(Message.user_id == user_id).where(Message.group_id.is_(None))  # type: ignore
                    if target_user_id is not None and target_user_id != user_id:
                        return []
                else:
                    statement = statement.where(Message.group_id == group_id)
                    if target_user_id is not None:
                        statement = statement.where(Message.user_id == target_user_id)

                if content_query:
                    statement = statement.where(
                        col(Message.content).like(self._like_pattern(content_query), escape="\\")
                    )
                if target_user_name:
                    statement = statement.where(
                        col(Message.user_name).like(self._like_pattern(target_user_name), escape="\\")
                    )
                if msg_id is not None:
                    statement = statement.where(Message.msg_id == msg_id)
                if start_time is not None:
                    statement = statement.where(Message.time >= start_time)
                if end_time is not None:
                    statement = statement.where(Message.time <= end_time)
                if role is not None:
                    statement = statement.where(Message.role == role)

                statement = (
                    statement.order_by(desc(Message.time), desc(Message.id))
                    .limit(max(1, min(limit, 500)))
                    .offset(max(0, min(offset, 5000)))
                )
                return session.exec(statement).all()

        return await _run_database(self.engine, _do)

    async def search_message_details(  # noqa: C901
        self,
        *,
        group_id: int | None,
        user_id: int | None,
        content_query: str,
        target_user_id: int | None = None,
        target_user_name: str | None = None,
        msg_id: int | None = None,
        start_time: int | None = None,
        end_time: int | None = None,
        role: str | None = None,
        limit: int = 50,
        offset: int = 0,
        sort: str = "relevance",
        bot_user_id: int | None = None,
    ) -> list[MessageSearchResult]:
        """Search messages while retaining FTS score and a display snippet.

        ``search_messages`` remains the compatibility API returning ``Message``
        objects. This method is for callers that need ranking metadata without
        exposing FTS implementation details in the regular message model.
        """
        cleaned_query = content_query.strip()
        if not cleaned_query:
            return []
        if group_id is None and user_id is None:
            return []
        if group_id is None and target_user_id is not None and target_user_id != user_id:
            return []

        def _do():
            with Session(self.engine) as session:
                if self._can_use_fts(cleaned_query):
                    try:
                        return self._search_messages_fts_details(
                            session,
                            group_id=group_id,
                            user_id=user_id,
                            content_query=cleaned_query,
                            target_user_id=target_user_id,
                            target_user_name=target_user_name,
                            msg_id=msg_id,
                            start_time=start_time,
                            end_time=end_time,
                            role=role,
                            limit=limit,
                            offset=offset,
                            sort=sort,
                            bot_user_id=bot_user_id,
                        )
                    except Exception as exc:
                        logger.warning("FTS5 message detail search failed; falling back to LIKE: %s: %s", type(exc).__name__, exc)
                conditions = [
                    Message.source_type == MESSAGE_SOURCE_TYPE_NORMAL,
                    *self._bot_scope_conditions(bot_user_id),
                ]
                if group_id is None:
                    conditions.extend((Message.group_id.is_(None), Message.user_id == user_id))
                else:
                    conditions.append(Message.group_id == group_id)
                    if target_user_id is not None:
                        conditions.append(Message.user_id == target_user_id)
                conditions.append(col(Message.content).like(self._like_pattern(cleaned_query), escape="\\"))
                if target_user_name:
                    conditions.append(
                        col(Message.user_name).like(self._like_pattern(target_user_name), escape="\\")
                    )
                if msg_id is not None:
                    conditions.append(Message.msg_id == msg_id)
                if start_time is not None:
                    conditions.append(Message.time >= start_time)
                if end_time is not None:
                    conditions.append(Message.time <= end_time)
                if role is not None:
                    conditions.append(Message.role == role)
                messages = session.exec(
                    select(Message)
                    .where(*conditions, visible_qq_message())
                    .order_by(desc(Message.time), desc(Message.id))
                    .limit(max(1, min(limit, 500)))
                    .offset(max(0, min(offset, 5000)))
                ).all()
                return [
                    MessageSearchResult(message=message, snippet=message.content[:200])
                    for message in messages
                ]

        return await _run_database(self.engine, _do)
