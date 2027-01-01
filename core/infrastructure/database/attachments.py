"""Attachment persistence: atomic file staging, indexing and cleanup."""

import asyncio
import hashlib
import logging
import os
import posixpath
import threading
import time
from contextlib import contextmanager, suppress

from sqlalchemy import Engine, select, text
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from core.concurrency import conversation_workspace_key
from core.infrastructure.paths import state_dir
from core.media import ResolvedMedia, resolve_media

from .engine import _run_database, run_repository
from .models import MessageAttachment, attachment_gc
from .objects import LocalObjects, ObjectStorage, StagedWrite
from .rows import _attachments_for_message, _find_message, _refresh_message_model_states

logger = logging.getLogger(__name__)

_ATTACHMENT_KIND_DIRECTORIES = {
    "image": "images",
    "audio": "audio",
    "video": "videos",
    "file": "files",
}
_ATTACHMENT_WRITE_LOCKS = tuple(threading.Lock() for _ in range(64))


@contextmanager
def _lock_attachment_paths(paths: list[str]):
    # A generated filename can acquire its message ID only inside the transaction.
    # Lock its directory so staging, rollback and GC always agree on the lock.
    indexes = sorted(
        {
            int.from_bytes(hashlib.sha256(os.path.normcase(os.path.dirname(os.path.abspath(path))).encode("utf-8")).digest()[:2], "big")
            % len(_ATTACHMENT_WRITE_LOCKS)
            for path in paths
        }
    )
    locks = [_ATTACHMENT_WRITE_LOCKS[index] for index in indexes]
    for lock in locks:
        lock.acquire()
    try:
        yield
    finally:
        for lock in reversed(locks):
            lock.release()


def _message_workspace_key(user_id: int, group_id: int | None) -> str:
    return conversation_workspace_key(user_id, group_id)


def _attachment_paths(user_id: int, group_id: int | None, *parts: str) -> tuple[str, str]:
    workspace_key = _message_workspace_key(user_id, group_id)
    physical_path = os.path.join(state_dir(), "sandbox", "memory", workspace_key, *parts)
    virtual_path = posixpath.join("/memory", workspace_key, *parts)
    return physical_path, virtual_path


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


class _MessageAttachmentManager:
    """通用附件索引：记录、查询和按 DB 清理文件。"""

    def __init__(self, engine, objects: ObjectStorage | None = None, media_ttl_days: int = 30):
        self.media_ttl_days = media_ttl_days
        self.objects = objects or LocalObjects()
        self.engine = engine

    async def insert_attachment(
        self,
        *,
        msg_time: int,
        msg_id: int | None,
        user_id: int,
        group_id: int | None,
        kind: str,
        physical_path: str,
        virtual_path: str,
        file_name: str,
        file_size: int | None,
        expires_at: int,
        source_type: str = "message",
        mime_type: str | None = None,
        sha256: str | None = None,
        metadata_json: str = "{}",
        message_id: int | None = None,
    ) -> MessageAttachment:
        def _do():
            workspace_key = _message_workspace_key(user_id, group_id)
            now_ms = int(time.time() * 1000)
            with Session(self.engine, expire_on_commit=False) as session:
                message = _find_message(
                    session, msg_time, message_id=message_id, scope=(user_id, group_id), msg_id=msg_id,
                )
                resolved_id = message.id if message is not None else message_id
                attachment = session.scalars(
                    select(MessageAttachment).where(MessageAttachment.physical_path == physical_path).limit(1)
                ).first()
                affected_message_times = {msg_time}
                if attachment is None:
                    attachment = MessageAttachment(
                        msg_time=msg_time,
                        message_id=resolved_id,
                        msg_id=msg_id,
                        user_id=user_id,
                        group_id=group_id,
                        workspace_key=workspace_key,
                        kind=kind,
                        source_type=source_type,
                        file_name=file_name,
                        mime_type=mime_type,
                        file_size=file_size,
                        sha256=sha256,
                        physical_path=physical_path,
                        virtual_path=virtual_path,
                        created_at=now_ms,
                        expires_at=expires_at,
                        metadata_json=metadata_json,
                    )
                else:
                    affected_message_times.add(attachment.msg_time)
                    attachment.msg_time = msg_time
                    attachment.message_id = resolved_id
                    attachment.msg_id = msg_id
                    attachment.user_id = user_id
                    attachment.group_id = group_id
                    attachment.workspace_key = workspace_key
                    attachment.kind = kind
                    attachment.source_type = source_type
                    attachment.file_name = file_name
                    attachment.mime_type = mime_type
                    attachment.file_size = file_size
                    attachment.sha256 = sha256
                    attachment.virtual_path = virtual_path
                    attachment.expires_at = expires_at
                    attachment.metadata_json = metadata_json
                session.add(attachment)
                session.flush()
                _refresh_message_model_states(session, affected_message_times)
                session.commit()
                return attachment

        def _locked_do():
            with _lock_attachment_paths([physical_path]):
                return _do()

        # Cancelling to_thread does not stop a pending SQLite commit. Settle the
        # worker before the caller checks ownership and removes staged files.
        write = asyncio.create_task(_run_database(self.engine, _locked_do))
        try:
            return await asyncio.shield(write)
        except asyncio.CancelledError:
            with suppress(Exception):
                await write
            raise

    async def insert_images(
        self, msg_time: int, user_id: int, group_id: int | None, images: list[bytes],
        *, message_id: int | None = None,
    ) -> list[str]:
        attachments = await self.insert_media(
            msg_time=msg_time,
            msg_id=None,
            user_id=user_id,
            group_id=group_id,
            media=[resolve_media(image, "image") for image in images],
            message_id=message_id,
        )
        return [attachment.physical_path for attachment in attachments]

    async def insert_media(
        self,
        *,
        msg_time: int,
        msg_id: int | None,
        user_id: int,
        group_id: int | None,
        media: list[ResolvedMedia],
        source_type: str = "message",
        message_id: int | None = None,
    ) -> list[MessageAttachment]:
        """Persist downloaded media and create attachment rows in one DB operation."""

        def _do():

            now_ms = int(time.time() * 1000)
            expires_ms = now_ms + self.media_ttl_days * 86400 * 1000
            workspace_key = _message_workspace_key(user_id, group_id)
            inserted: list[MessageAttachment] = []
            pending_writes: list[StagedWrite] = []
            try:
                with Session(self.engine, expire_on_commit=False) as session:
                    session.execute(text("BEGIN IMMEDIATE"))
                    message = _find_message(
                        session, msg_time, message_id=message_id, scope=(user_id, group_id), msg_id=msg_id,
                    )
                    resolved_id = message.id if message is not None else message_id
                    affected_message_times = {msg_time}
                    for index, item in enumerate(media):
                        stem = f"{msg_time}-m{resolved_id}" if resolved_id is not None else str(msg_time)
                        file_name = f"{stem}_{index}{item.extension}"
                        file_path, virtual_path = _attachment_paths(
                            user_id,
                            group_id,
                            _ATTACHMENT_KIND_DIRECTORIES[item.kind],
                            file_name,
                        )
                        pending_writes.append(self.objects.stage(file_path, item.data))

                        attachment = session.scalars(
                            select(MessageAttachment).where(MessageAttachment.physical_path == file_path).limit(1)
                        ).first()
                        if attachment is None:
                            attachment = MessageAttachment(
                                msg_time=msg_time,
                                message_id=resolved_id,
                                msg_id=msg_id,
                                user_id=user_id,
                                group_id=group_id,
                                workspace_key=workspace_key,
                                kind=item.kind,
                                source_type=source_type,
                                file_name=file_name,
                                mime_type=item.mime_type,
                                file_size=len(item.data),
                                sha256=_sha256_bytes(item.data),
                                physical_path=file_path,
                                virtual_path=virtual_path,
                                created_at=now_ms,
                                expires_at=expires_ms,
                            )
                        else:
                            affected_message_times.add(attachment.msg_time)
                            attachment.msg_time = msg_time
                            attachment.message_id = resolved_id
                            attachment.msg_id = msg_id
                            attachment.user_id = user_id
                            attachment.group_id = group_id
                            attachment.workspace_key = workspace_key
                            attachment.kind = item.kind
                            attachment.source_type = source_type
                            attachment.file_name = file_name
                            attachment.mime_type = item.mime_type
                            attachment.file_size = len(item.data)
                            attachment.sha256 = _sha256_bytes(item.data)
                            attachment.virtual_path = virtual_path
                            attachment.expires_at = expires_ms
                        session.add(attachment)
                        inserted.append(attachment)
                    session.flush()
                    _refresh_message_model_states(session, affected_message_times)
                    for pending_write in pending_writes:
                        pending_write.install()
                    session.commit()
            except Exception:
                for pending_write in reversed(pending_writes):
                    try:
                        pending_write.rollback()
                    except OSError as exc:
                        logger.warning("回滚未提交媒体文件失败: %s", exc)
                raise
            for pending_write in pending_writes:
                pending_write.finish()
            return inserted

        def _locked_do():
            target_paths = [
                _attachment_paths(
                    user_id,
                    group_id,
                    _ATTACHMENT_KIND_DIRECTORIES[item.kind],
                    f"{msg_time}_{index}{item.extension}",
                )[0]
                for index, item in enumerate(media)
            ]
            with _lock_attachment_paths(target_paths):
                return _do()

        return await _run_database(self.engine, _locked_do)

    async def select_by_msg_time(
        self, msg_time: int, *, message_id: int | None = None,
    ) -> list[MessageAttachment]:
        def _do(bind):
            with Session(bind) as session:
                message = _find_message(session, msg_time, message_id=message_id)
                if message is not None:
                    return _attachments_for_message(session, message)
                statement = (
                    select(MessageAttachment)
                    .where(MessageAttachment.msg_time == msg_time)
                    .order_by(MessageAttachment.id)
                )
                if message_id is not None:
                    statement = statement.where(MessageAttachment.message_id == message_id)
                return session.scalars(statement).all()

        return await run_repository(self.engine, _do)

    async def select_by_msg_times(
        self, msg_times: list[int], *, kind: str | None = None
    ) -> dict[int, list[MessageAttachment]]:
        def _do(bind):
            attachments_by_time: dict[int, list[MessageAttachment]] = {}
            if not msg_times:
                return attachments_by_time
            with Session(bind) as session:
                statement = select(MessageAttachment).where(MessageAttachment.msg_time.in_(msg_times))
                if kind is not None:
                    statement = statement.where(MessageAttachment.kind == kind)
                statement = statement.order_by(MessageAttachment.msg_time, MessageAttachment.file_name)
                for attachment in session.scalars(statement).all():
                    attachments_by_time.setdefault(attachment.msg_time, []).append(attachment)
            return attachments_by_time

        return await run_repository(self.engine, _do)

    async def available_paths(self, by_time, workspace_key: str | None) -> set[str]:
        keys = {
            row.physical_path
            for rows in by_time.values()
            for row in rows
            if workspace_key is None or row.workspace_key == workspace_key
        }
        if not keys:
            return set()
        return await asyncio.to_thread(lambda: {key for key in keys if self.objects.exists(key)})

    def load_files(self, records: list[MessageAttachment]) -> tuple[list[bytes], int]:
        files: list[bytes] = []
        missing = 0
        for record in sorted(records, key=lambda item: item.file_name):
            try:
                files.append(self.objects.read(record.physical_path))
            except (FileNotFoundError, ValueError):
                missing += 1
        return files, missing

    def _collect(self, path: str) -> None:
        # Serialize against a replacement between the last-reference check and unlink.
        with _lock_attachment_paths([path]), Session(self.engine) as session:
            session.execute(text("BEGIN IMMEDIATE"))
            key = attachment_gc.c.physical_path == path
            queued = session.scalar(select(attachment_gc.c.physical_path).where(key))
            if queued and session.scalar(select(MessageAttachment.id).where(
                MessageAttachment.physical_path.in_(self.objects.reference_keys(path))
            ).limit(1)) is None:
                self.objects.delete(path)
            session.execute(attachment_gc.delete().where(key))
            session.commit()

    async def cleanup_expired_attachments(self, now_ms: int | None = None) -> int:
        def _do():
            cutoff = int(time.time() * 1000) if now_ms is None else now_ms
            cleaned = 0
            with Session(self.engine) as session:
                session.execute(text("BEGIN IMMEDIATE"))
                expired = session.scalars(select(MessageAttachment).where(MessageAttachment.expires_at < cutoff)).all()
                affected_message_times = {record.msg_time for record in expired}
                expired_paths = {record.physical_path for record in expired}
                for record in expired:
                    session.delete(record)
                    cleaned += 1
                session.flush()
                if expired_paths:
                    session.execute(insert(attachment_gc).on_conflict_do_nothing(),
                                    [{"physical_path": path} for path in expired_paths])
                _refresh_message_model_states(session, affected_message_times)
                session.commit()
                pending = session.scalars(select(attachment_gc.c.physical_path)).all()
            for path in pending:
                try:
                    self._collect(path)
                except (OSError, ValueError):
                    logger.warning("附件清理失败，保留待办记录", exc_info=True)
            return cleaned

        return await _run_database(self.engine, _do)


class _MessageAttachmentFacadeMixin:
    """``MessageDatabase`` attachment API, delegated to the attachment manager."""

    engine: Engine
    _attachments: _MessageAttachmentManager

    async def insert_images(
        self, msg_time: int, user_id: int, group_id: int | None, images: list[bytes],
        *, message_id: int | None = None,
    ) -> list[str]:
        self._attachments.engine = self.engine
        return await self._attachments.insert_images(msg_time, user_id, group_id, images, message_id=message_id)

    async def insert_media(self, **kwargs) -> list[MessageAttachment]:
        self._attachments.engine = self.engine
        return await self._attachments.insert_media(**kwargs)

    async def insert_attachment(self, **kwargs) -> MessageAttachment:
        self._attachments.engine = self.engine
        return await self._attachments.insert_attachment(**kwargs)

    async def select_image_attachments_by_msg_time(
        self, msg_time: int, *, message_id: int | None = None,
    ) -> list[MessageAttachment]:
        attachments = await self.select_attachments_by_msg_time(msg_time, message_id=message_id)
        return [attachment for attachment in attachments if attachment.kind == "image"]

    async def select_attachments_by_msg_time(
        self, msg_time: int, *, message_id: int | None = None,
    ) -> list[MessageAttachment]:
        self._attachments.engine = self.engine
        return await self._attachments.select_by_msg_time(msg_time, message_id=message_id)

    def load_attachment_files(self, records: list[MessageAttachment]) -> tuple[list[bytes], int]:
        return self._attachments.load_files(records)

    async def cleanup_expired_attachments(self, now_ms: int | None = None) -> int:
        self._attachments.engine = self.engine
        return await self._attachments.cleanup_expired_attachments(now_ms=now_ms)
