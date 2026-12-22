"""Optional learning partition backend."""

import json
from contextlib import AbstractAsyncContextManager
from importlib import import_module
from typing import LiteralString, Protocol

from ..core import canonical


class _Cursor(Protocol):
    async def fetchone(self) -> tuple[str, ...] | None: ...


class _Connection(Protocol):
    async def execute(self, query: LiteralString, params: tuple[str, ...] | None = None) -> _Cursor: ...


class PostgresLearningStore:
    def __init__(self, dsn: str):
        self._dsn = dsn

    async def _connect(self) -> AbstractAsyncContextManager[_Connection]:
        try:
            driver = import_module("psycopg")
        except ModuleNotFoundError as exc:
            if exc.name != "psycopg":
                raise
            raise RuntimeError("PostgreSQL storage requires hyperbot[postgres]") from exc
        return await driver.AsyncConnection.connect(self._dsn)

    async def initialize(self) -> None:
        async with await self._connect() as db:
            await db.execute(
                "CREATE TABLE IF NOT EXISTS hyperbot_learning_v1 (id TEXT PRIMARY KEY, revision BIGINT NOT NULL, body TEXT NOT NULL)"
            )

    async def apply(self, key: str, fn=None):
        async with await self._connect() as db:
            if fn:
                await db.execute("SET LOCAL lock_timeout='5s'")
                await db.execute(
                    "INSERT INTO hyperbot_learning_v1 VALUES (%s,0,'{}') ON CONFLICT DO NOTHING", (key,)
                )
            query = (
                "SELECT body FROM hyperbot_learning_v1 WHERE id=%s FOR UPDATE"
                if fn
                else "SELECT body FROM hyperbot_learning_v1 WHERE id=%s"
            )
            row = await (await db.execute(query, (key,))).fetchone()
            state = json.loads(row[0]) if row else {}
            if not fn:
                return state
            result = fn(state)
            await db.execute(
                "UPDATE hyperbot_learning_v1 SET body=%s,revision=revision+1 WHERE id=%s",
                (canonical(state), key),
            )
            return result
