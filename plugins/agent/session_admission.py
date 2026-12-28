"""Bound the QQ work awaiting preparation, execution and delivery."""

from __future__ import annotations

import asyncio
import logging
from collections import Counter, deque
from collections.abc import Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from utils.database.qq_sessions import QqSessionKey
from utils.database.schema import platform_message_key

if TYPE_CHECKING:
    from utils.database import MessageDatabase
    from utils.database.qq_sessions import QqSessionStore

    from .qq_request import QqRequest

logger = logging.getLogger(__name__)

MAX_PENDING_PER_USER = 4
MAX_PENDING_PER_GROUP = 16
QQ_REQUEST_CANCELLED = object()

_pending: dict[QqSessionKey, deque[QqAdmission]] = {}
_group_counts: Counter[tuple[int, int]] = Counter()


@dataclass(slots=True, eq=False)
class QqAdmission:
    key: QqSessionKey
    sequence: int | None
    task: asyncio.Task | None
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    sources: frozenset[str] = frozenset()
    running: bool = False
    cancelled: bool = False

    async def wait(self) -> None:
        await self.ready.wait()

    def cancel(self) -> None:
        if self.cancelled:
            return
        self.cancelled = True
        if self.task is not None:
            self.task.cancel(QQ_REQUEST_CANCELLED)

    def release(self) -> None:
        queue = _pending[self.key]
        queue.remove(self)
        if queue:
            queue[0].ready.set()
        else:
            del _pending[self.key]
        if self.key.group_id is not None:
            group = (self.key.bot_id, self.key.group_id)
            _group_counts[group] -= 1
            if not _group_counts[group]:
                del _group_counts[group]


def find_pending(key: QqSessionKey, sequence: int) -> QqAdmission | None:
    return next((entry for entry in _pending.get(key, ()) if entry.sequence == sequence), None)


def reserve(key: QqSessionKey, sequence: int | None = None) -> QqAdmission | None:
    queue = _pending.get(key)
    if queue is not None and len(queue) >= MAX_PENDING_PER_USER:
        return None
    group = (key.bot_id, key.group_id) if key.group_id is not None else None
    if group is not None and _group_counts[group] >= MAX_PENDING_PER_GROUP:
        return None
    entry = QqAdmission(key, sequence, asyncio.current_task() if sequence is not None else None)
    if queue is None:
        queue = _pending[key] = deque()
        entry.ready.set()
    queue.append(entry)
    if group is not None:
        _group_counts[group] += 1
    return entry


def cancel_group_work(bot_id: int, group_id: int, *, user_id: int | None = None, sequence: int | None = None) -> None:
    for key, queue in _pending.items():
        if (key.bot_id, key.group_id) != (bot_id, group_id) or (user_id is not None and user_id != key.user_id):
            continue
        for entry in queue:
            if sequence is None or entry.sequence == sequence or str(sequence) in entry.sources or entry.running:
                entry.cancel()


@dataclass(frozen=True, slots=True)
class CancelRequest:
    sequence: int | None


@dataclass(frozen=True, slots=True)
class AdmissionResult:
    stored_time: int | None = None
    notice: str | None = None


async def _cancel_request(db: MessageDatabase, key: QqSessionKey, sequence: int | None) -> str:
    if sequence is None:
        return "请引用你的触发消息发送 /cancel，或使用 /cancel <消息序号>。"
    pending = find_pending(key, sequence)
    if pending is None:
        return "这条消息没有可取消的本人请求。"
    platform_key = platform_message_key(msg_id=sequence, user_id=key.user_id, group_id=key.group_id, bot_user_id=key.bot_id)
    if platform_key is None:
        return "无法确认请求所属会话。"
    await db.qq_lifecycle.cancel_ingress(platform_key)
    pending.cancel()
    return "已请求停止处理这条消息。"


async def _store_incoming(
    db: MessageDatabase, ctx: QqRequest, key: QqSessionKey, scope: AsyncExitStack,
    *, raw_text: str, raw_segments_json: str, normalized_version: int, needs_forward: bool,
):
    """Keep insertion and ingress cleanup registration under the same workspace lock."""
    result = await db.insert(
        time=ctx.msg_time,
        msg_id=ctx.event_id,
        user_id=key.user_id,
        sender_user_id=key.user_id,
        group_id=key.group_id,
        user_name=ctx.user_name,
        user_nickname=ctx.user_nickname,
        user_card=ctx.user_card,
        role="user" if key.user_id != key.bot_id else "assistant",
        content=raw_text,
        bot_user_id=key.bot_id,
        directly_mentions_bot=ctx.direct_mention,
        raw_segments_json=raw_segments_json,
        normalized_version=normalized_version,
        normalized_status="partial" if needs_forward else "complete",
        track_qq_ingress=ctx.admission is not None,
    )
    lifecycle = getattr(db, "qq_lifecycle", None)
    if lifecycle is not None and ctx.admission is not None and result is not None and (result.inserted or result.resume_ingress):
        platform_key = platform_message_key(
            msg_id=ctx.event_id, user_id=key.user_id, group_id=key.group_id, bot_user_id=key.bot_id,
        )
        if platform_key is not None:
            scope.push_async_callback(lifecycle.finish_ingress, platform_key)
    return result


async def admit_incoming(
    db: MessageDatabase, ctx: QqRequest, key: QqSessionKey, scope: AsyncExitStack,
    *, raw_text: str, raw_segments_json: str, normalized_version: int, needs_forward: bool,
    cancel: CancelRequest | None, serialize: Callable,
) -> AdmissionResult:
    """Reserve, persist and authorize ingress before any expensive normalization."""
    if find_pending(key, ctx.event_id) is not None:
        return AdmissionResult()
    if cancel is None and key.user_id != key.bot_id:
        ctx.admission = reserve(key, ctx.event_id)
    if ctx.admission is not None:
        scope.callback(ctx.admission.release)

    inserted = await serialize(
        f"qq-ingress:{key.bot_id}:{ctx.workspace_key}",
        lambda: _store_incoming(
            db, ctx, key, scope, raw_text=raw_text, raw_segments_json=raw_segments_json,
            normalized_version=normalized_version, needs_forward=needs_forward,
        ),
    )
    if inserted is not None and not inserted.inserted and not getattr(inserted, "resume_ingress", False):
        logger.info("忽略已处理的平台消息: group_id=%s message_seq=%s", key.group_id, ctx.event_id)
        return AdmissionResult()
    if key.user_id == key.bot_id:
        return AdmissionResult()
    if cancel is not None:
        return AdmissionResult(notice=await _cancel_request(db, key, cancel.sequence))
    if ctx.admission is None:
        return AdmissionResult()
    ctx.message_id = inserted.message_id if inserted is not None else None
    lifecycle = getattr(db, "qq_lifecycle", None)
    if (
        key.group_id is not None and ctx.message_id is not None and lifecycle is not None
        and not await lifecycle.permits(key.bot_id, key.group_id, key.user_id, ctx.message_id, ctx.event_id)
    ):
        return AdmissionResult()
    return AdmissionResult(stored_time=getattr(inserted, "time", ctx.msg_time))


async def enqueue_turn(sessions: QqSessionStore, key: QqSessionKey, trigger_id: int, scope: AsyncExitStack) -> bool:
    """Register cleanup before waiting so cancellation cannot orphan a queued turn."""
    enqueue = asyncio.create_task(sessions.enqueue(key, trigger_id))

    async def close_turn() -> None:
        try:
            if await asyncio.shield(enqueue):
                await sessions.interrupt(trigger_id)
        except Exception as exc:
            logger.warning("会话状态结算失败: %s", type(exc).__name__)

    scope.push_async_callback(close_turn)
    return await asyncio.shield(enqueue)
