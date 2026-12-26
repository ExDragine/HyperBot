"""SQLite BatchSpendStore for Harness budgets, on the existing application engine."""

from collections.abc import Sequence
from decimal import Decimal
from functools import lru_cache
from time import time

from pydantic_ai_harness.spend_limits import SpendEntry, Spent
from sqlalchemy import Connection, Engine

from .engine import _run_database, get_engine

# Reserved receipt, disjoint from the SDK's response IDs. Its parent key includes
# the sender and Monday date, and deleting an expired counter cascades to it.
_LOW_QUOTA_NOTICE = "hyperbot:low-quota"


@lru_cache(maxsize=8)
def _initialize(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.exec_driver_sql("""
            CREATE TABLE IF NOT EXISTS qq_spend (
                key TEXT PRIMARY KEY, usd TEXT NOT NULL, tokens INTEGER NOT NULL,
                requests INTEGER NOT NULL, unpriced INTEGER NOT NULL, expires REAL
            )
        """)
        conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_qq_spend_expiry ON qq_spend(expires)")
        conn.exec_driver_sql("""
            CREATE TABLE IF NOT EXISTS qq_spend_receipt (
                key TEXT NOT NULL REFERENCES qq_spend(key) ON DELETE CASCADE,
                token TEXT NOT NULL, PRIMARY KEY (key, token)
            ) WITHOUT ROWID
        """)


def _read(conn: Connection, key: str, now: float) -> Spent:
    row = conn.exec_driver_sql(
        "SELECT usd, tokens, requests, unpriced FROM qq_spend WHERE key=? AND (expires IS NULL OR expires>?)",
        (key, now),
    ).first()
    if row is None:
        return Spent()
    return Spent(usd=Decimal(row[0]), tokens=row[1], requests=row[2], unpriced_requests=row[3])


def _increment(conn: Connection, entry: SpendEntry, now: float) -> None:
    conn.exec_driver_sql(
        "INSERT OR IGNORE INTO qq_spend(key, usd, tokens, requests, unpriced) VALUES (?, '0', 0, 0, 0)",
        (entry.key,),
    )
    if entry.token is not None:
        receipt = conn.exec_driver_sql(
            "INSERT OR IGNORE INTO qq_spend_receipt(key, token) VALUES (?, ?)", (entry.key, entry.token),
        )
        if receipt.rowcount == 0:
            return
    # Preserve decimal precision even if a provider has a known fractional price.
    usd = _read(conn, entry.key, now).usd + entry.usd
    expires = None if entry.ttl is None else now + entry.ttl.total_seconds()
    conn.exec_driver_sql(
        "UPDATE qq_spend SET usd=?, tokens=tokens+?, requests=requests+?, unpriced=unpriced+?, expires=? WHERE key=?",
        (str(usd), entry.tokens, entry.requests, entry.unpriced, expires, entry.key),
    )


class SqliteSpendStore:
    def __init__(self, engine: Engine | None = None):
        self.engine = engine if engine is not None else get_engine()

    async def claim_warning(self, key: str, tokens: int) -> bool:
        """Deduplicate across chats and workers, only for a still-current reading."""
        def claim():
            _initialize(self.engine)
            with self.engine.begin() as conn:
                result = conn.exec_driver_sql(
                    "INSERT OR IGNORE INTO qq_spend_receipt(key, token) "
                    "SELECT key, ? FROM qq_spend WHERE key=? AND tokens=? AND (expires IS NULL OR expires>?)",
                    (_LOW_QUOTA_NOTICE, key, tokens, time()),
                )
                return result.rowcount == 1

        return await _run_database(self.engine, claim)

    async def release_warning(self, key: str) -> None:
        """Allow a later turn to notify only when QQ definitively rejected the send."""
        def release():
            with self.engine.begin() as conn:
                conn.exec_driver_sql(
                    "DELETE FROM qq_spend_receipt WHERE key=? AND token=?", (key, _LOW_QUOTA_NOTICE),
                )

        await _run_database(self.engine, release)

    async def get_many(self, keys: Sequence[str]) -> dict[str, Spent]:
        def read():
            _initialize(self.engine)
            with self.engine.connect() as conn:
                now = time()
                return {key: _read(conn, key, now) for key in keys}

        return await _run_database(self.engine, read)

    async def add_many(self, entries: Sequence[SpendEntry]) -> dict[str, Spent]:
        def write():
            _initialize(self.engine)
            with self.engine.begin() as conn:
                conn.exec_driver_sql("BEGIN IMMEDIATE")
                now = time()
                conn.exec_driver_sql("DELETE FROM qq_spend WHERE expires <= ?", (now,))
                for entry in entries:
                    _increment(conn, entry, now)
                return {entry.key: _read(conn, entry.key, now) for entry in entries}

        return await _run_database(self.engine, write)
