"""Optional learning partition backend."""

import json

from ..core import canonical


class PostgresLearningStore:
    def __init__(self, dsn: str):
        self._dsn = dsn

    async def initialize(self):
        from psycopg import AsyncConnection

        async with await AsyncConnection.connect(self._dsn) as db:
            await db.execute(
                "CREATE TABLE IF NOT EXISTS hyperbot_learning_v1 (id TEXT PRIMARY KEY, revision BIGINT NOT NULL, body TEXT NOT NULL)"
            )

    async def apply(self, key, fn=None):
        from psycopg import AsyncConnection

        async with await AsyncConnection.connect(self._dsn) as db:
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
