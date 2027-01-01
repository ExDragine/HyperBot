"""SQLite BatchSpendStore for Harness budgets, in the service's own ledger."""

import asyncio
from collections.abc import Sequence
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from time import time

from pydantic_ai_harness.spend_limits import SpendEntry, Spent
from sqlalchemy import Connection, Engine, create_engine, event

from core.infrastructure.paths import deployment_option, state_dir

from .async_sqlite import run_transaction
from .budget_schema import LEDGER_SCHEMA


def get_engine(url: str | None = None) -> Engine:
    if url is None:
        path = Path(deployment_option("HARNESS_BUDGET_DB") or state_dir() / "budget.db").absolute()
        path.parent.mkdir(parents=True, exist_ok=True)
        url = f"sqlite:///{path.as_posix()}"
    return _engine(url)


@lru_cache(maxsize=8)
def _engine(url: str) -> Engine:
    engine = create_engine(url, connect_args={"check_same_thread": False})

    @event.listens_for(engine, "connect")
    def configure(conn, record):
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA journal_mode=WAL")

    return engine


# Reserved receipt, disjoint from the SDK's response IDs. Its parent key includes
# the sender and Monday date, and deleting an expired counter cascades to it.
_LOW_QUOTA_NOTICE = "hyperbot:low-quota"


@lru_cache(maxsize=8)
def _initialize(engine: Engine) -> None:
    with engine.begin() as conn:
        for statement in LEDGER_SCHEMA:
            conn.exec_driver_sql(statement)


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

    async def _run(self, operation):
        if self.engine.url.database in (None, "", ":memory:"):
            _initialize(self.engine)
        else:
            await asyncio.to_thread(_initialize, self.engine)
        return await run_transaction(self.engine, operation)

    async def claim_warning(self, key: str, usd: Decimal) -> bool:
        """Deduplicate across chats and workers, only for a still-current reading."""
        def claim(conn):
            result = conn.exec_driver_sql(
                "INSERT OR IGNORE INTO qq_spend_receipt(key, token) "
                "SELECT key, ? FROM qq_spend WHERE key=? AND usd=? AND (expires IS NULL OR expires>?)",
                (_LOW_QUOTA_NOTICE, key, str(usd), time()),
            )
            return result.rowcount == 1

        return await self._run(claim)

    async def release_warning(self, key: str) -> None:
        """Allow a later turn to notify only when QQ definitively rejected the send."""
        def release(conn):
            conn.exec_driver_sql(
                "DELETE FROM qq_spend_receipt WHERE key=? AND token=?", (key, _LOW_QUOTA_NOTICE),
            )

        await self._run(release)

    async def get_many(self, keys: Sequence[str]) -> dict[str, Spent]:
        def read(conn):
            now = time()
            return {key: _read(conn, key, now) for key in keys}

        return await self._run(read)

    async def add_many(self, entries: Sequence[SpendEntry]) -> dict[str, Spent]:
        def write(conn):
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            now = time()
            conn.exec_driver_sql("DELETE FROM qq_spend WHERE expires <= ?", (now,))
            for entry in entries:
                _increment(conn, entry, now)
            return {entry.key: _read(conn, entry.key, now) for entry in entries}

        return await self._run(write)
