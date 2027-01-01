"""``MessageDatabase``: message rows, rendered history and counters.

The class body keeps the order and text of the historical single-module
implementation.  Search lives in :mod:`core.infrastructure.database.search` and the
attachment API in :mod:`core.infrastructure.database.attachments`; both are mixed in so
``MessageDatabase`` keeps its previous public surface.
"""

import json

from sqlalchemy import Engine, desc, func, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from core.attachment_refs import preferred_attachment_records
from core.contracts.message_envelope import AgentAttachment, content_for_persisted_images, serialize_agent_payload
from core.contracts.sessions import MessageInsertResult, platform_message_key
from core.infrastructure.database.migrate import upgrade_database

from .attachments import _message_workspace_key, _MessageAttachmentFacadeMixin, _MessageAttachmentManager
from .engine import get_engine, run_repository
from .fts import ensure_message_fts
from .models import (
    MESSAGE_SOURCE_TYPE_FORWARD_NODE,
    MESSAGE_SOURCE_TYPE_NORMAL,
    Message,
)
from .objects import ObjectStorage
from .qq_lifecycle import QqIngress, QqLifecycleStore, group_boundaries, visible_qq_message
from .qq_sessions import QqSessionStore, persist_session_reply, qq_session_metrics
from .rows import (
    _REPLY_CONTEXT_UNSET,
    _attachment_agent_payload,
    _find_message,
    _message_agent_payload,
    _message_reply_payload,
    _refresh_message_model_state,
    _ReplyContextUnset,
)
from .schema import ensure_database_performance_indexes
from .search import _MessageSearchMixin


class MessageDatabase(_MessageAttachmentFacadeMixin, _MessageSearchMixin):
    def __init__(self, *, engine: Engine | None = None, objects: ObjectStorage | None = None, media_ttl_days: int = 30):
        self.engine = engine if engine is not None else get_engine()
        self._attachments = _MessageAttachmentManager(self.engine, objects, media_ttl_days)
        upgrade_database(self.engine)
        self.qq_sessions = QqSessionStore(self.engine)
        self.qq_lifecycle = QqLifecycleStore(self.engine)
        ensure_database_performance_indexes(self.engine)
        ensure_message_fts(self.engine)

    async def insert(
        self,
        time: int,
        msg_id: int | None,
        user_id: int,
        group_id: int | None,
        user_name: str | None,
        role: str,
        content: str,
        raw_segments_json: str | None = None,
        normalized_version: int = 0,
        normalized_status: str = "legacy",
        source_type: str = MESSAGE_SOURCE_TYPE_NORMAL,
        parent_msg_id: int | None = None,
        parent_msg_time: int | None = None,
        parent_forward_id: str | None = None,
        user_nickname: str | None = None,
        user_card: str | None = None,
        reply_context_json: str | None = None,
        sender_user_id: int | None = None,
        bot_user_id: int | None = None,
        directly_mentions_bot: bool = False,
        session_trigger_id: int | None = None,
        delivery_status: str = "delivered",
        text_sequences: tuple[str, ...] | None = None,
        track_qq_ingress: bool = False,
    ) -> MessageInsertResult:
        def _do(bind):
            with Session(bind, expire_on_commit=False) as session:
                resolved_sender_user_id = sender_user_id
                if resolved_sender_user_id is None and (group_id is not None or role != "assistant"):
                    resolved_sender_user_id = user_id
                message = Message(
                    time=time,
                    platform_key=platform_message_key(
                        msg_id=msg_id, user_id=user_id, group_id=group_id,
                        bot_user_id=bot_user_id, source_type=source_type,
                    ),
                    msg_id=msg_id,
                    user_id=user_id,
                    group_id=group_id,
                    user_name=user_name,
                    role=role,
                    content=content,
                    raw_segments_json=raw_segments_json,
                    normalized_version=normalized_version,
                    normalized_status=normalized_status,
                    source_type=source_type,
                    parent_msg_id=parent_msg_id,
                    parent_msg_time=parent_msg_time,
                    parent_forward_id=parent_forward_id,
                    user_nickname=user_nickname,
                    user_card=user_card,
                    reply_context_json=reply_context_json,
                    sender_user_id=resolved_sender_user_id,
                    bot_user_id=bot_user_id,
                    directly_mentions_bot=directly_mentions_bot,
                )
                if session_trigger_id is not None:
                    result = persist_session_reply(session, session_trigger_id, message, delivery_status, text_sequences)
                    session.commit()
                    return result
                session.add(message)
                try:
                    if track_qq_ingress and message.platform_key is not None:
                        session.flush()
                        session.execute(sqlite_insert(QqIngress).values(
                            platform_key=message.platform_key, cancelled=False,
                        ).on_conflict_do_nothing())
                    session.commit()
                except IntegrityError:
                    session.rollback()
                    if message.platform_key is None:
                        raise
                    existing = session.scalars(
                        select(Message).where(Message.platform_key == message.platform_key)
                    ).first()
                    if existing is None:
                        raise
                    pending = session.get(QqIngress, existing.platform_key) if track_qq_ingress else None
                    return MessageInsertResult(
                        message_id=existing.persisted_id, time=existing.time, inserted=False,
                        resume_ingress=pending is not None and not pending.cancelled,
                    )
                return MessageInsertResult(message_id=message.persisted_id, time=message.time, inserted=True)

        result = await run_repository(self.engine, _do)
        if session_trigger_id is not None:
            qq_session_metrics["settled"] += 1
        return result

    async def select(
        self,
        user_id: int | None = None,
        group_id: int | None = None,
        query_numbers: int = 20,
        before_time: int | None = None,
        *,
        bot_user_id: int | None = None,
    ):
        def _do(bind):
            with Session(bind) as session:
                if group_id is not None:
                    statement = select(Message).where(Message.group_id == group_id)
                elif user_id:
                    statement = (
                        select(Message)
                        .where(Message.user_id == user_id)
                        .where(Message.group_id.is_(None))
                    )
                else:
                    return None
                statement = statement.where(Message.source_type == MESSAGE_SOURCE_TYPE_NORMAL, visible_qq_message())
                if bot_user_id is not None:
                    statement = statement.where(Message.bot_user_id == bot_user_id)
                if before_time is not None:
                    statement = statement.where(Message.time < before_time)
                statement = statement.order_by(desc(Message.time), desc(Message.id)).limit(query_numbers)
                results = session.scalars(statement)
                return results.all()

        return await run_repository(self.engine, _do)

    async def count_intervening_group_messages(
        self, *, group_id: int, bot_user_id: int, user_id: int,
        after_time: int, after_message_id: int | None, limit: int = 5,
    ) -> int:
        """Count other members' new messages, stopping at the reply threshold."""
        def read(bind):
            conditions = [
                Message.group_id == group_id,
                Message.bot_user_id == bot_user_id,
                Message.source_type == MESSAGE_SOURCE_TYPE_NORMAL,
                Message.role == "user",
                Message.user_id != user_id,
                Message.user_id != bot_user_id,
            ]
            if after_message_id is not None:
                conditions.append(Message.id > after_message_id)
            else:
                conditions.append(Message.time > after_time)
            with Session(bind) as session:
                return len(session.scalars(select(Message.id).where(*conditions).limit(limit)).all())

        return await run_repository(self.engine, read)

    async def select_recent_media_message(
        self,
        *,
        user_id: int,
        group_id: int | None,
        before_time: int,
        after_time: int,
        limit: int = 20,
        bot_user_id: int | None = None,
    ) -> Message | None:
        """Return the newest same-sender message carrying raw image/file segments.

        This deliberately uses the strict current QQ scope rather than the
        broader private-memory compatibility scope. Media paths and Milky file
        identifiers must never cross a group/private workspace boundary.
        """

        def _do(bind):
            with Session(bind) as session:
                conditions = [
                    Message.source_type == MESSAGE_SOURCE_TYPE_NORMAL,
                    Message.role == "user",
                    Message.time < before_time,
                    Message.time >= after_time,
                    Message.raw_segments_json.is_not(None),
                    visible_qq_message(),
                ]
                if group_id is None:
                    conditions.extend((Message.group_id.is_(None), Message.user_id == user_id))
                else:
                    conditions.extend((Message.group_id == group_id, Message.user_id == user_id))
                if bot_user_id is not None:
                    conditions.append(Message.bot_user_id == bot_user_id)
                    if group_id is not None:
                        boundaries = group_boundaries(session, bot_user_id, group_id, user_id)
                        if any(not item.active for item in boundaries):
                            return None
                        conditions.append(Message.id > max((item.message_floor for item in boundaries), default=0))
                statement = (
                    select(Message)
                    .where(*conditions)
                    .order_by(desc(Message.time), desc(Message.id))
                    .limit(max(1, min(limit, 100)))
                )
                for message in session.scalars(statement).all():
                    try:
                        segments = json.loads(message.raw_segments_json or "[]")
                    except json.JSONDecodeError:
                        continue
                    if isinstance(segments, list) and any(
                        isinstance(segment, dict) and segment.get("type") in {"image", "file"}
                        for segment in segments
                    ):
                        return message
                return None

        return await run_repository(self.engine, _do)

    async def select_by_msg_id(
        self,
        *,
        msg_id: int,
        group_id: int | None,
        peer_user_id: int | None = None,
        bot_user_id: int | None = None,
    ) -> Message | None:
        if group_id is None and peer_user_id is None:
            raise ValueError("私聊消息查询必须提供 peer_user_id")

        def _do(bind):
            with Session(bind) as session:
                statement = select(Message).where(Message.msg_id == msg_id)
                if bot_user_id is not None:
                    statement = statement.where(Message.bot_user_id == bot_user_id)
                statement = statement.where(Message.source_type == MESSAGE_SOURCE_TYPE_NORMAL, visible_qq_message())
                if group_id is None:
                    statement = statement.where(Message.group_id.is_(None))
                    statement = statement.where(Message.user_id == peer_user_id)
                else:
                    statement = statement.where(Message.group_id == group_id)
                statement = statement.order_by(desc(Message.time), desc(Message.id)).limit(1)
                return session.scalars(statement).first()

        return await run_repository(self.engine, _do)

    async def update_message_normalization(
        self,
        *,
        time: int,
        content: str,
        raw_segments_json: str | None,
        normalized_version: int,
        normalized_status: str,
        message_id: int | None = None,
    ) -> None:
        def _do(bind):
            with Session(bind) as session:
                message = _find_message(session, time, message_id=message_id)
                if message is None:
                    return
                message.content = content
                message.model_content = None
                if raw_segments_json is not None:
                    message.raw_segments_json = raw_segments_json
                message.normalized_version = normalized_version
                message.normalized_status = normalized_status
                session.add(message)
                session.flush()
                _refresh_message_model_state(session, time, message_id=message.id)
                session.commit()

        await run_repository(self.engine, _do)

    async def finalize_message_context(
        self,
        *,
        time: int,
        message_id: int | None = None,
        reply_context_json: str | None | _ReplyContextUnset = _REPLY_CONTEXT_UNSET,
    ) -> None:
        """Rebuild the model-facing view after lazy attachments resolve."""

        def _do(bind):
            with Session(bind) as session:
                _refresh_message_model_state(
                    session,
                    time,
                    message_id=message_id,
                    reply_context_json=reply_context_json,
                )
                session.commit()

        await run_repository(self.engine, _do)

    async def replace_derived_messages(
        self,
        *,
        parent_msg_time: int,
        parent_msg_id: int | None,
        user_id: int,
        group_id: int | None,
        role: str,
        derived_messages: list,
        normalized_version: int,
        parent_message_id: int | None = None,
    ) -> None:
        def _do(bind):
            with Session(bind) as session:
                parent = _find_message(
                    session, parent_msg_time, message_id=parent_message_id,
                    scope=(user_id, group_id), msg_id=parent_msg_id,
                )
                resolved_parent_id = parent.id if parent is not None else parent_message_id
                statement = select(Message).where(Message.source_type != MESSAGE_SOURCE_TYPE_NORMAL)
                if resolved_parent_id is not None:
                    statement = statement.where(Message.parent_message_id == resolved_parent_id)
                else:
                    statement = statement.where(
                        Message.parent_msg_time == parent_msg_time,
                        Message.parent_message_id.is_(None),
                        Message.group_id == group_id,
                    )
                    if group_id is None:
                        statement = statement.where(Message.user_id == user_id)
                existing = session.scalars(statement).all()
                for message in existing:
                    session.delete(message)

                for item in derived_messages:
                    message = Message(
                        time=getattr(item, "time_ms", None) or parent_msg_time,
                        msg_id=None,
                        user_id=user_id,
                        group_id=group_id,
                        user_name=getattr(item, "sender_name", None),
                        role=role,
                        content=getattr(item, "content", ""),
                        raw_segments_json=getattr(item, "raw_segments_json", None),
                        normalized_version=normalized_version,
                        normalized_status="complete",
                        source_type=MESSAGE_SOURCE_TYPE_FORWARD_NODE,
                        parent_msg_id=parent_msg_id,
                        parent_msg_time=parent_msg_time,
                        parent_message_id=resolved_parent_id,
                        parent_forward_id=getattr(item, "forward_id", None),
                    )
                    session.add(message)
                session.commit()

        await run_repository(self.engine, _do)

    async def prepare_message(
        self,
        user_id: int | None = None,
        group_id: int | None = None,
        query_numbers: int = 20,
        before_time: int | None = None,
        *,
        bot_user_id: int | None = None,
    ):
        messages = await self.select(
            user_id=user_id,
            group_id=group_id,
            query_numbers=query_numbers,
            before_time=before_time,
            bot_user_id=bot_user_id,
        )
        if not messages:
            return []
        messages = list(reversed(messages))
        workspace_user_id = user_id if user_id is not None else messages[-1].user_id
        if before_time is None:
            messages = messages[:-1]
        return await self.prepare_message_records(
            messages,
            accessible_workspace_key=_message_workspace_key(workspace_user_id, group_id),
        )

    async def prepare_message_records(
        self,
        messages: list[Message],
        *,
        accessible_workspace_key: str | None = None,
    ) -> list[dict[str, object]]:
        """Render already-selected records in chronological order for an LLM."""
        if not messages:
            return []
        messages = sorted(messages, key=lambda message: (message.time, message.id or 0))
        messages_seq: list[dict[str, object]] = []

        all_msg_times = [m.time for m in messages]

        self._attachments.engine = self.engine
        attachments_by_time = await self._attachments.select_by_msg_times(all_msg_times)

        available = await self._attachments.available_paths(attachments_by_time, accessible_workspace_key)
        quote_sequences = {}
        for message in messages:
            if message.bot_user_id is not None and message.group_id is not None:
                quote = _message_reply_payload(message) or {}
                if (sequence := quote.get("message_id")) is not None:
                    quote_sequences.setdefault((message.bot_user_id, message.group_id), set()).add(str(sequence))
        recalled_quotes = {
            scope: await QqLifecycleStore(self.engine).recalled(*scope, sequences)
            for scope, sequences in quote_sequences.items()
        }

        for message in messages:
            msg_attachments = [
                attachment for attachment in attachments_by_time.get(message.time, [])
                if (
                    attachment.message_id == message.id
                    if attachment.message_id is not None
                    else attachment.group_id == message.group_id
                    and attachment.user_id == message.user_id
                    and attachment.msg_id in (None, message.msg_id)
                )
            ]
            msg_attachments = preferred_attachment_records(msg_attachments)
            attachment_refs: list[AgentAttachment] = []
            missing_kinds: list[str] = []
            message_workspace_key = _message_workspace_key(message.user_id, message.group_id)
            same_workspace = (
                accessible_workspace_key is None
                or message_workspace_key == accessible_workspace_key
            )
            for attachment in msg_attachments:
                if (
                    accessible_workspace_key is not None
                    and attachment.workspace_key != accessible_workspace_key
                ):
                    continue
                if attachment.physical_path not in available:
                    missing_kinds.append(attachment.kind)
                    continue
                attachment_refs.append(_attachment_agent_payload(attachment))
            content_text = content_for_persisted_images(
                message.content,
                sum(attachment.get("kind") == "image" for attachment in attachment_refs),
            )
            if missing_kinds:
                content_text += "\n" + " ".join(f"[{kind}附件已过期]" for kind in missing_kinds)

            quote = _message_reply_payload(message) or {}
            quote_visible = str(quote.get("message_id")) not in recalled_quotes.get((message.bot_user_id, message.group_id), ())
            payload = _message_agent_payload(
                message,
                content=content_text,
                attachments=attachment_refs,
                include_reply_to=same_workspace and quote_visible,
                include_attachment_refs=same_workspace,
            )
            messages_seq.append(
                {
                    "role": message.role,
                    "content": serialize_agent_payload(payload),
                }
            )

        return messages_seq

    async def count_group_messages_since(self, *, group_id: int, since_time: int) -> int:
        def _do(bind):
            with Session(bind) as session:
                statement = (
                    select(func.count())
                    .select_from(Message)
                    .where(Message.group_id == group_id)
                    .where(Message.source_type == MESSAGE_SOURCE_TYPE_NORMAL)
                    .where(Message.time >= since_time)
                )
                return int(session.scalars(statement).one())

        return await run_repository(self.engine, _do)

    async def latest_group_role_message_time(self, *, group_id: int, role: str) -> int | None:
        def _do(bind):
            with Session(bind) as session:
                statement = (
                    select(Message.time)
                    .where(Message.group_id == group_id)
                    .where(Message.role == role)
                    .where(Message.source_type == MESSAGE_SOURCE_TYPE_NORMAL)
                    .order_by(desc(Message.time), desc(Message.id))
                    .limit(1)
                )
                return session.scalars(statement).first()

        return await run_repository(self.engine, _do)

    async def select_message_timeline(
        self,
        message_id: int,
        *,
        window_ms: int = 5 * 60 * 1000,
        limit: int = 100,
    ) -> list[Message]:
        """Return the same conversation around a persisted message hit."""
        bounded_window = max(0, min(window_ms, 24 * 60 * 60 * 1000))
        bounded_limit = max(1, min(limit, 500))

        def _do(bind):
            with Session(bind) as session:
                anchor = session.scalars(
                    select(Message)
                    .where(Message.id == message_id)
                    .where(Message.source_type == MESSAGE_SOURCE_TYPE_NORMAL)
                ).first()
                if anchor is None:
                    return []
                conditions = [
                    Message.source_type == MESSAGE_SOURCE_TYPE_NORMAL,
                    Message.time >= anchor.time - bounded_window,
                    Message.time <= anchor.time + bounded_window,
                ]
                if anchor.group_id is None:
                    conditions.extend((Message.group_id.is_(None), Message.user_id == anchor.user_id))
                else:
                    conditions.append(Message.group_id == anchor.group_id)
                return session.scalars(
                    select(Message)
                    .where(*conditions)
                    .order_by(Message.time, Message.id)
                    .limit(bounded_limit)
                ).all()

        return await run_repository(self.engine, _do)
