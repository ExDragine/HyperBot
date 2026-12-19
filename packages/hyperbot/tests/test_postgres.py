import os
from uuid import uuid4

import pytest

from hyperbot import PostgresLearningStore, SQLiteStore


@pytest.mark.skipif(not os.getenv("HYPERBOT_TEST_DSN"), reason="requires a dedicated PostgreSQL database")
async def test_postgres():
    backend = PostgresLearningStore(os.environ["HYPERBOT_TEST_DSN"])
    await backend.initialize()
    key = uuid4().hex
    async with SQLiteStore(learning_backend=backend) as db:
        await db.apply("learning", key, lambda s: s.update(counter=1))
        assert await db.apply("learning", key) == {"counter": 1}

        def fail(s):
            s["counter"] = 2
            raise RuntimeError

        with pytest.raises(RuntimeError):
            await db.apply("learning", key, fail)
        assert await db.apply("learning", key) == {"counter": 1}
