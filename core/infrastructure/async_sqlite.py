"""SQLite connection policy, shared as source by the two independent releases."""
from contextlib import asynccontextmanager
from functools import lru_cache

from sqlalchemy import Engine, event
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

SQLITE_BUSY_TIMEOUT_MS = 5000
SQLITE_CACHE_SIZE_KIB = 65536
SQLITE_MMAP_SIZE_BYTES = 256 * 1024 * 1024


def _configure_sqlite_connection(dbapi_connection, _connection_record, *, memory_database: bool) -> None:
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
        if not memory_database:
            cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA temp_store=MEMORY")
        cursor.execute(f"PRAGMA cache_size=-{SQLITE_CACHE_SIZE_KIB}")
        cursor.execute(f"PRAGMA mmap_size={SQLITE_MMAP_SIZE_BYTES}")
        cursor.execute("PRAGMA optimize=0x10002")
    finally:
        cursor.close()


@lru_cache(maxsize=8)
def _async_engine(url) -> AsyncEngine:
    # No persistent worker threads or pooled connections shared across event loops.
    engine = create_async_engine(url.set(drivername="sqlite+aiosqlite"), poolclass=NullPool)
    event.listen(engine.sync_engine, "connect", lambda conn, record: _configure_sqlite_connection(
        conn, record, memory_database=False,
    ))
    return engine


async def run_repository(engine: Engine, operation):
    """Run SQL-only callbacks against an async connection. Sessions own their transaction."""
    if engine.url.database in (None, "", ":memory:"):
        return operation(engine)
    async with _async_engine(engine.url).connect() as connection:
        return await connection.run_sync(operation)


async def run_transaction(engine: Engine, operation):
    """Execute a Core operation with commit on success and rollback on error."""
    if engine.url.database in (None, "", ":memory:"):
        with engine.begin() as connection:
            return operation(connection)
    async with _async_engine(engine.url).begin() as connection:
        return await connection.run_sync(operation)


@asynccontextmanager
async def write_connection(engine: Engine):
    """Keep one SQLite writer lease across a read, a domain change and its flush."""
    if engine.url.database in (None, "", ":memory:"):
        with engine.begin() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            yield connection
        return
    async with _async_engine(engine.url).begin() as connection:
        await connection.exec_driver_sql("BEGIN IMMEDIATE")
        yield connection
