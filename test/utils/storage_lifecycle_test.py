"""Regression checks using disposable state directories only."""
# ruff: noqa: S101
import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from core.bridge.client import Delivery
from core.bridge.worker import WorkerTurn
from core.contracts.sessions import QqSessionKey
from core.infrastructure.database import MessageDatabase, get_engine
from core.infrastructure.database.models import MessageAttachment, attachment_gc
from core.infrastructure.database.objects import LocalObjects
from core.infrastructure.database.qq_sessions import PendingConfirmation
from scripts.storage import backup, restore


@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HYPERBOT_STATE_DIR", "state")
    Path("state").mkdir()
    return MessageDatabase(engine=get_engine("sqlite:///state/hyperbot.db"))


@pytest.mark.asyncio
async def test_failed_unlink_survives_restart_without_deleting_replacement(local, monkeypatch):
    path = Path("state/sandbox/memory/dm-7/files/test.txt")
    path.parent.mkdir(parents=True)
    path.write_bytes(b"data")
    args = {"msg_id": 1, "user_id": 7, "group_id": None, "kind": "file", "file_name": path.name, "file_size": 4,
                "physical_path": str(path), "virtual_path": "/memory/dm-7/files/test.txt"}
    await local.insert_attachment(msg_time=1, expires_at=2, **args)
    with monkeypatch.context() as scope:
        def fail(*_):
            raise PermissionError
        scope.setattr(LocalObjects, "delete", fail)
        assert await local.cleanup_expired_attachments(now_ms=3) == 1
    assert path.exists()
    with Session(local.engine) as session:
        assert session.scalar(select(attachment_gc.c.physical_path)) == str(path)
        assert not session.scalar(select(MessageAttachment.id))
    reopened = MessageDatabase(engine=local.engine)
    await reopened.insert_attachment(msg_time=4, expires_at=7, **args)
    assert await reopened.cleanup_expired_attachments(now_ms=5) == 0
    assert path.exists()
    assert await reopened.cleanup_expired_attachments(now_ms=8) == 1
    assert not path.exists()


@pytest.mark.asyncio
async def test_gc_rollback_keeps_index_and_file(local):
    path = Path("state/sandbox/memory/dm-7/files/tracked")
    path.parent.mkdir(parents=True)
    path.touch()
    await local.insert_attachment(msg_time=1, msg_id=1, user_id=7, group_id=None, kind="file",
                                  physical_path=str(path), virtual_path="/memory/dm-7/files/tracked",
                                  file_name=path.name, file_size=0, expires_at=2)
    def fail(_):
        raise RuntimeError("commit failed")
    event.listen(Session, "before_commit", fail)
    try:
        with pytest.raises(RuntimeError, match="commit failed"):
            await local.cleanup_expired_attachments(now_ms=3)
    finally:
        event.remove(Session, "before_commit", fail)
    assert path.exists()
    with Session(local.engine) as session:
        assert session.scalar(select(MessageAttachment.id))
        assert not session.scalar(select(attachment_gc.c.physical_path))


@pytest.mark.parametrize("name", [".env", "sandbox/memory/dm-7/SOUL.md", "sandbox/memory/dm-7/files/../../../../.env"])
def test_unmanaged_files_are_never_removed(local, name):
    with pytest.raises(ValueError):
        LocalObjects().delete(str(Path("state") / name))


@pytest.mark.asyncio
async def test_unacknowledged_send_survives_restart(local):
    key = QqSessionKey(99, None, 10)
    trigger = (await local.insert(1000, 99, 10, None, "u", "user", "hi", bot_user_id=99)).message_id
    store = local.qq_sessions
    await store.enqueue(key, trigger)
    await store.start(key, trigger, 1000, {"content": "hi"}, limit=10)
    await store.begin_delivery(trigger)
    await store.record_confirmation(trigger, {"102"}, True)
    await local.insert(1100, 102, 10, None, "bot", "assistant", "ok", bot_user_id=99, session_trigger_id=trigger)
    reopened = MessageDatabase(engine=local.engine)
    await reopened.qq_sessions.interrupt()
    with Session(local.engine) as session:
        assert session.get_one(PendingConfirmation, trigger).sequences == '["102"]'
    assert not await reopened.qq_sessions.enqueue(key, trigger)
    await reopened.qq_sessions.finish_confirmation(trigger)
    with Session(local.engine) as session:
        assert session.get(PendingConfirmation, trigger) is None


@pytest.mark.asyncio
async def test_ack_timeout_only_retries_identical_receipt():
    worker = WorkerTurn.__new__(WorkerTurn)
    worker.scope = None
    worker.confirmation = None
    worker.confirm_lock = asyncio.Lock()
    worker.recovery = SimpleNamespace(clear_recovery=AsyncMock())
    worker.verified = False
    calls = []
    async def submit(method, params):
        calls.append((method, dict(params)))
        await worker.confirm(params)
        if len(calls) == 1:
            raise TimeoutError
    sender = Delivery(SimpleNamespace(ext_method=submit), "live")
    with pytest.raises(PermissionError):
        await worker.confirm({"sequences": [], "success": True})
    worker.verified = True
    await sender.delivered({"11"}, True)
    assert len(calls) == 2 and calls[0] == calls[1]
    worker.recovery.clear_recovery.assert_awaited_once()
    with pytest.raises(PermissionError):
        await sender.delivered({"12"}, True)


def test_backup_includes_wal_and_rejects_corruption(local, tmp_path):
    root = tmp_path / "state"
    attachment = Path("sandbox/memory/dm-1/files/upload.db")
    (root / attachment).parent.mkdir(parents=True)
    (root / attachment).write_bytes(b"opaque")
    (root / ".env").write_text("private")
    with local.engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO user(name, model) VALUES ('abc', 'test')")
    dest = tmp_path / "snapshot"
    backup("bot", root, dest)
    recovered = tmp_path / "restored"
    restore("bot", dest, recovered)
    assert not (recovered / ".env").exists()
    assert (recovered / attachment).read_bytes() == b"opaque"
    with closing(sqlite3.connect(recovered / "hyperbot.db")) as db:
        assert db.execute("SELECT name FROM user").fetchone() == ("abc",)
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == ("003_confirmations",)
    with pytest.raises(FileExistsError):
        restore("bot", dest, recovered)
    (dest / "payload" / attachment).write_bytes(b"bad")
    with pytest.raises(ValueError, match="manifest"):
        restore("bot", dest, tmp_path / "bad")
    assert not (tmp_path / "bad").exists()


def test_legacy_harness_backup(tmp_path):
    root = tmp_path / "old"
    steps = Path("cache/harness-tasks/a/steps.db")
    (root / steps).parent.mkdir(parents=True)
    for name in (steps, "cache/budget.db"):
        with closing(sqlite3.connect(root / name)) as db:
            db.execute("CREATE TABLE example (id INTEGER PRIMARY KEY)")
    backup("harness", root, tmp_path / "snap", legacy=True)
    restore("harness", tmp_path / "snap", tmp_path / "clean")
    assert (tmp_path / "clean" / steps).is_file()
    assert (tmp_path / "clean/cache/budget.db").is_file()


def test_versioned_database_cannot_silently_lose_a_table(local):
    with local.engine.begin() as conn:
        conn.exec_driver_sql("DROP TABLE platform_event_actions")
    with pytest.raises(RuntimeError, match="platform_event_actions"):
        MessageDatabase(engine=local.engine)


def test_invalid_unversioned_inbox_is_not_stamped(tmp_path):
    from sqlalchemy import inspect

    engine = get_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE platform_event_actions (event_key TEXT PRIMARY KEY)")
    with pytest.raises(RuntimeError, match="platform_event_actions"):
        MessageDatabase(engine=engine)
    assert inspect(engine).get_table_names() == ["platform_event_actions"]


def test_wrong_backup_role_cannot_report_success(local, tmp_path):
    root = tmp_path / "state"
    (root / "sandbox").mkdir()
    (root / "sandbox/object").write_bytes(b"data")
    with pytest.raises(ValueError, match="role"):
        backup("harness", root, tmp_path / "wrong")
    assert not (tmp_path / "wrong").exists()


@pytest.mark.asyncio
async def test_gc_preserves_relative_and_absolute_references(local):
    path = Path("state/sandbox/memory/dm-7/files/shared.txt")
    path.parent.mkdir(parents=True)
    path.write_bytes(b"data")
    for when, key in enumerate((path, path.absolute()), start=1):
        await local.insert_attachment(msg_time=when, msg_id=when, user_id=7, group_id=None, kind="file",
                                      physical_path=str(key), virtual_path="/memory/dm-7/files/shared.txt",
                                      file_name=path.name, file_size=4, expires_at=when)
    assert await local.cleanup_expired_attachments(now_ms=2) == 1
    assert path.read_bytes() == b"data"
    assert await local.cleanup_expired_attachments(now_ms=3) == 1
    assert not path.exists()


def test_misnamed_nonunique_index_cannot_disable_message_deduplication(local):
    with local.engine.begin() as conn:
        conn.exec_driver_sql("DROP INDEX ux_message_platform_key")
        conn.exec_driver_sql("CREATE INDEX ux_message_platform_key ON message(platform_key)")
    with pytest.raises(RuntimeError, match="ux_message_platform_key"):
        MessageDatabase(engine=local.engine)


@pytest.mark.parametrize(("role", "legacy", "database"), [
    ("bot", False, "hyperbot.db"), ("harness", True, "cache/budget.db"),
])
def test_backup_refuses_orphaned_wal(tmp_path, role, legacy, database):
    root = tmp_path / "state"
    folder = (root / database).parent / "sandbox"
    folder.mkdir(parents=True)
    (folder / "sample").touch()
    (root / (database + "-wal")).touch()
    with pytest.raises(ValueError, match="sidecars"):
        backup(role, root, tmp_path / "snapshot", legacy=legacy)
    assert not (tmp_path / "snapshot").exists()
