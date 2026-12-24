"""Versioned, atomic partitions. Mutators must be synchronous and free of external effects."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

from pydantic_ai.conversation_store import ConversationStore, InMemoryConversationStore

from ..core import Conflict, canonical
from .parts import TaskParts, upgrade

# Concurrent first connections can race SQLite's journal-mode transition
# even with busy_timeout set. Only serialize the pragma, never the transaction.
_journal_mode_lock = threading.Lock()


class SQLiteStore:
    def __init__(
        self,
        directory: str | Path | None = None,
        *,
        learning_backend=None,
        conversation_store: ConversationStore | None = None,
    ):
        self.directory = Path(directory) if directory and str(directory) != ":memory:" else None
        self._connections: dict[str, sqlite3.Connection] = {}
        self._lock = threading.Lock()
        self.closed = False
        self.backend = learning_backend
        self._conversations = conversation_store

    @property
    def conversations(self) -> ConversationStore:
        """Create a native store only for callers who persist whole conversations."""
        with self._lock:
            if self.closed:
                raise RuntimeError("store closed")
            if self._conversations is None:
                if self.directory:
                    from pydantic_ai_harness.conversation_store import SqliteConversationStore

                    self._conversations = SqliteConversationStore(
                        database=self.directory / "conversations.sqlite"
                    )
                else:
                    self._conversations = InMemoryConversationStore()
            return self._conversations

    def _connect(self, name):
        if self.closed:
            raise RuntimeError("store closed")
        if name not in {"tasks", "learning", "catalog", "supervisor", "groups"}:
            raise ValueError(name)
        if name not in self._connections:
            if self.directory:
                self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            db = sqlite3.connect(
                self.directory / (name + ".sqlite") if self.directory else ":memory:",
                check_same_thread=False,
                isolation_level=None,
            )
            try:
                db.execute("PRAGMA busy_timeout=5000")
                with _journal_mode_lock:
                    db.execute("PRAGMA journal_mode=WAL")
                db.execute("BEGIN IMMEDIATE")
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version > (2 if name == "tasks" else 1):
                    raise Conflict("unsupported schema")
                if not version:
                    db.execute(
                        "CREATE TABLE partitions (id TEXT PRIMARY KEY, revision INTEGER NOT NULL, body TEXT NOT NULL)"
                    )
                    db.execute("PRAGMA user_version=1")
                if name == "tasks" and version < 2:
                    upgrade(db)
                db.commit()
            except BaseException:
                db.close()
                raise
            self._connections[name] = db
        return self._connections[name]

    def _apply(self, name, key, fn, fields=None, item=None):
        with self._lock:
            db = self._connect(name)
            try:
                db.execute("BEGIN IMMEDIATE" if fn else "BEGIN")
                row = db.execute("SELECT body FROM partitions WHERE id=?", (key,)).fetchone()
                state = json.loads(row[0]) if row else {}
                parts = TaskParts(db, key, state, fields, item) if name == "tasks" else None
                if not fn:
                    db.commit()
                    return state
                result = fn(state)
                if parts:
                    state = parts.split(state)
                db.execute(
                    "INSERT INTO partitions VALUES (?,1,?) ON CONFLICT(id) DO UPDATE SET revision=revision+1,body=excluded.body",
                    (key, canonical(state)),
                )
                db.commit()
                return result
            except BaseException:
                db.rollback()
                raise

    async def task_state(self, key, fn=None, *, fields=(), item=None):
        """Internal partial view. Only selected fields may be edited."""
        return await asyncio.to_thread(self._apply, "tasks", key, fn, fields, item)

    async def apply(self, name: str, key: str, fn=None) -> Any:
        if self.closed:
            raise RuntimeError("store closed")
        if name == "learning" and self.backend:
            return await self.backend.apply(key, fn)
        return await asyncio.to_thread(self._apply, name, key, fn)

    def _close(self):
        with self._lock:
            self.closed = True
            for db in self._connections.values():
                db.close()
            self._connections.clear()

    async def close(self):
        await asyncio.to_thread(self._close)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.close()
