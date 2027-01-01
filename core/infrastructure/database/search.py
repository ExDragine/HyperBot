"""Full-text and LIKE message search over the persisted message table."""

import logging

from sqlalchemy import ColumnElement, Engine, column, desc, func, literal_column, select, table, text
from sqlalchemy.orm import Session

from .engine import run_repository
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

    def _can_use_fts(self, session, content_query: str | None) -> bool:
        if not content_query or len(content_query.strip()) < MESSAGE_FTS_MIN_QUERY_LENGTH:
            return False
        return session.execute(text(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'message_fts' LIMIT 1"
        )).first() is not None

    @staticmethod
    def _search_messages_fts(
        content_query: str, conditions: list[ColumnElement[bool]], limit: int, offset: int, sort: str,
    ):
        # Scope the matched rows before ranking/pagination, exactly as for LIKE.
        fts = table("message_fts", column("rowid"))
        index = literal_column("message_fts")
        score = func.bm25(index).label("score")
        snippet = func.snippet(index, 0, "[", "]", "…", 12)
        statement = (
            select(Message, score, snippet)
            .join(fts, Message.id == fts.c.rowid)
            .where(index.match(_fts_query(content_query)), *conditions)
        )
        if sort == "relevance":
            statement = statement.order_by(score)
        return statement.order_by(desc(Message.time), desc(Message.id)).limit(limit).offset(offset)

    def _search_messages_fts_details(
        self, session: Session, content_query: str, conditions: list[ColumnElement[bool]],
        limit: int, offset: int, sort: str,
    ) -> list[MessageSearchResult]:
        statement = self._search_messages_fts(content_query, conditions, limit, offset, sort)
        return [
            MessageSearchResult(message=message, score=float(rank), snippet=excerpt)
            for message, rank, excerpt in session.execute(statement)
        ]

    def _search(
        self, session: Session, content_query: str | None, conditions: list[ColumnElement[bool]],
        limit: int, offset: int, sort: str,
    ) -> list[MessageSearchResult]:
        if content_query and self._can_use_fts(session, content_query):
            try:
                return self._search_messages_fts_details(session, content_query, conditions, limit, offset, sort)
            except Exception as exc:
                logger.warning("FTS5 message search failed; falling back to LIKE: %s: %s", type(exc).__name__, exc)

        statement = select(Message).where(*conditions)
        if content_query:
            statement = statement.where(Message.content.like(self._like_pattern(content_query), escape="\\"))
        statement = statement.order_by(desc(Message.time), desc(Message.id)).limit(limit).offset(offset)
        return [MessageSearchResult(message=message, snippet=message.content[:200]) for message in session.scalars(statement)]

    async def _search_results(
        self, *, group_id: int | None, user_id: int | None, content_query: str | None,
        target_user_id: int | None, target_user_name: str | None, msg_id: int | None,
        start_time: int | None, end_time: int | None, role: str | None, limit: int,
        offset: int, sort: str, bot_user_id: int | None,
    ) -> list[MessageSearchResult]:
        if group_id is None and (user_id is None or target_user_id not in (None, user_id)):
            return []

        conditions: list[ColumnElement[bool]] = [
            Message.source_type == MESSAGE_SOURCE_TYPE_NORMAL,
            Message.group_id == group_id,
            visible_qq_message(),
        ]
        if bot_user_id is not None:
            conditions.append(Message.bot_user_id == bot_user_id)
        sender = user_id if group_id is None else target_user_id
        if sender is not None:
            conditions.append(Message.user_id == sender)
        if target_user_name:
            conditions.append(Message.user_name.like(self._like_pattern(target_user_name), escape="\\"))
        if msg_id is not None:
            conditions.append(Message.msg_id == msg_id)
        if start_time is not None:
            conditions.append(Message.time >= start_time)
        if end_time is not None:
            conditions.append(Message.time <= end_time)
        if role is not None:
            conditions.append(Message.role == role)

        def _do(bind) -> list[MessageSearchResult]:
            with Session(bind) as session:
                return self._search(
                    session, content_query, conditions, max(1, min(limit, 500)), max(0, min(offset, 5000)), sort,
                )

        return await run_repository(self.engine, _do)

    async def search_messages(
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
        results = await self._search_results(
            group_id=group_id, user_id=user_id, content_query=content_query,
            target_user_id=target_user_id, target_user_name=target_user_name, msg_id=msg_id,
            start_time=start_time, end_time=end_time, role=role, limit=limit, offset=offset,
            sort=sort, bot_user_id=bot_user_id,
        )
        return [result.message for result in results]

    async def search_message_details(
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
        """Search messages while retaining FTS score and a display snippet."""
        cleaned_query = content_query.strip()
        if not cleaned_query:
            return []
        return await self._search_results(
            group_id=group_id, user_id=user_id, content_query=cleaned_query,
            target_user_id=target_user_id, target_user_name=target_user_name, msg_id=msg_id,
            start_time=start_time, end_time=end_time, role=role, limit=limit, offset=offset,
            sort=sort, bot_user_id=bot_user_id,
        )
