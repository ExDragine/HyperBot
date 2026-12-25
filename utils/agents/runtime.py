"""Conversation identity and serialization primitives."""

import asyncio
import hashlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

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
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    users: int = 0


_agent_locks: dict[tuple[asyncio.AbstractEventLoop, str], _LockEntry] = {}


async def run_serialized[T](
    lock_key: str,
    operation: Callable[[], Awaitable[T]],
    *,
    timeout: float | None = None,
) -> T:
    """Serialize one key per event loop. The timeout includes the FIFO wait."""
    key = (asyncio.get_running_loop(), str(lock_key))
    entry = _agent_locks.get(key)
    if entry is None:
        entry = _agent_locks[key] = _LockEntry()
    # Count waiters before yielding so cancellation never detaches a live lock.
    entry.users += 1
    try:
        async with asyncio.timeout(timeout), entry.lock:
            return await operation()
    finally:
        entry.users -= 1
        if not entry.users:
            _agent_locks.pop(key, None)
