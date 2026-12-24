"""Conversation identity and serialization primitives."""

import asyncio
import hashlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, cast

from utils.agent_protocol import normalize_workspace_key


def conversation_workspace_key(user_id: str | int, group_id: int | None) -> str:
    """Return a filesystem-safe key that cannot collide across chat scopes."""
    if group_id is not None:
        return normalize_workspace_key(f"group-{group_id}")
    normalized_user_id = str(user_id)
    if normalized_user_id.isascii() and normalized_user_id.isdecimal():
        return normalize_workspace_key(f"dm-{normalized_user_id}")
    digest = hashlib.sha256(normalized_user_id.encode("utf-8")).hexdigest()
    return normalize_workspace_key(f"dm-h-{digest}")


@dataclass
class _LockEntry:
    lock: asyncio.Lock
    users: int = 0
    active: int = 0
    changed: asyncio.Event = field(default_factory=asyncio.Event)


_agent_locks: dict[tuple[asyncio.AbstractEventLoop, str], _LockEntry] = {}


async def run_serialized(
    lock_key: str,
    operation: Callable[[], Awaitable],
    *,
    timeout: float | None = None,
):
    """Run exclusively, including against shared users of the same key."""
    return await run_bounded(lock_key, operation, limit=1, timeout=timeout)


async def run_bounded(
    lock_key: str,
    operation: Callable[[], Awaitable],
    *,
    limit: int,
    timeout: float | None = None,
):
    """FIFO admission per event loop. A limit of one drains readers and excludes new ones."""
    if limit < 1:
        raise ValueError("limit must be positive")
    key = (asyncio.get_running_loop(), str(lock_key))
    entry = _agent_locks.setdefault(key, _LockEntry(asyncio.Lock()))
    entry.users += 1
    try:
        async with asyncio.timeout(timeout):
            # Only the head waiter checks capacity. Keep the turnstile closed
            # for an exclusive operation so later readers cannot starve a writer.
            async with entry.lock:
                while entry.active >= limit:
                    entry.changed.clear()
                    await entry.changed.wait()
                if limit == 1:
                    return await cast(Awaitable[Any], operation())
                entry.active += 1
            try:
                return await cast(Awaitable[Any], operation())
            finally:
                entry.active -= 1
                entry.changed.set()
    finally:
        entry.users -= 1
        if not entry.users:
            _agent_locks.pop(key, None)
