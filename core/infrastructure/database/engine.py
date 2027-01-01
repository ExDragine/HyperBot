"""SQLite engines for async repositories, startup and file transactions."""

import asyncio
import sys
from functools import lru_cache
from pathlib import Path

from sqlalchemy import Engine, create_engine, event, make_url
from sqlalchemy.pool import StaticPool

from core.infrastructure.async_sqlite import SQLITE_BUSY_TIMEOUT_MS as SQLITE_BUSY_TIMEOUT_MS
from core.infrastructure.async_sqlite import SQLITE_CACHE_SIZE_KIB as SQLITE_CACHE_SIZE_KIB
from core.infrastructure.async_sqlite import SQLITE_MMAP_SIZE_BYTES as SQLITE_MMAP_SIZE_BYTES
from core.infrastructure.async_sqlite import _configure_sqlite_connection
from core.infrastructure.async_sqlite import run_repository as run_repository
from core.infrastructure.async_sqlite import run_transaction as run_transaction
from core.infrastructure.paths import deployment_option, state_dir


def _local_database_url() -> str:
    """Choose once on startup. Never move an existing SQLite database or its WAL."""
    configured = deployment_option("HYPERBOT_DB_DIR")
    root = Path(configured or state_dir("."))
    if not configured:
        root.mkdir(parents=True, exist_ok=True)
    if not root.is_dir():
        raise NotADirectoryError("HYPERBOT_DB_DIR must point to an existing SQLite directory")
    current = root / "hyperbot.db"
    legacy = root / "frontier.db"
    database = legacy if not current.exists() and legacy.is_file() else current
    return f"sqlite:///{database.as_posix()}"


DATABASE_FILE: str | None = None


async def _run_in_thread(func, *args, **kwargs):
    """将同步数据库操作放入线程池执行，避免阻塞 asyncio 事件循环。"""
    return await asyncio.to_thread(func, *args, **kwargs)


def _engine_uses_memory_database(engine: Engine) -> bool:
    return engine.url.get_backend_name() == "sqlite" and _is_memory_database(str(engine.url))


async def _run_database(engine: Engine, func, *args, **kwargs):
    if _engine_uses_memory_database(engine):
        return func(*args, **kwargs)
    return await _run_in_thread(func, *args, **kwargs)


def _is_memory_database(database_url: str) -> bool:
    return database_url in {"sqlite://", "sqlite:///:memory:"} or database_url.endswith(":memory:")


@lru_cache(maxsize=8)
def _cached_engine(database_url: str) -> Engine:
    kwargs: dict[str, object] = {}
    memory_database = _is_memory_database(database_url)
    if database_url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
    if memory_database:
        kwargs["poolclass"] = StaticPool
    engine = create_engine(database_url, **kwargs)
    event.listen(
        engine,
        "connect",
        lambda dbapi_connection, connection_record: _configure_sqlite_connection(
            dbapi_connection,
            connection_record,
            memory_database=memory_database,
        ),
    )
    return engine


def _default_database_url() -> str:
    """Resolve the default database URL through the ``core.infrastructure.database`` facade.

    ``DATABASE_FILE`` is owned by the package so that deployments and tests can
    monkeypatch ``core.infrastructure.database.DATABASE_FILE`` exactly as they did when this
    code lived in a single module.  The value is therefore read at call time
    instead of being bound at import time.
    """
    facade = sys.modules.get(__package__ or "core.infrastructure.database")
    configured = getattr(facade, "DATABASE_FILE", None) if facade is not None else None
    if isinstance(configured, str) and configured:
        return configured
    return DATABASE_FILE or _local_database_url()


def get_engine(database_url: str | None = None) -> Engine:
    url = make_url(database_url or _default_database_url())
    if url.database and url.database != ":memory:":
        # Sync and async pools must keep using the same file even if cwd changes later.
        url = url.set(database=Path(url.database).absolute().as_posix())
    return _cached_engine(str(url))
