# ruff: noqa: S101
import sqlite3
from contextlib import closing

import pytest

from core.infrastructure.budget_schema import LEDGER_SCHEMA
from scripts.export_budget import export_budget


def test_only_budget_and_receipts_leave_the_bot(tmp_path):
    old, new = tmp_path / "old.db", tmp_path / "cache/budget.db"
    with closing(sqlite3.connect(old)) as db, db:
        for sql in LEDGER_SCHEMA:
            db.execute(sql)
        db.execute("CREATE TABLE message(content TEXT)")
        db.execute("INSERT INTO message VALUES ('test message')")
        db.execute("INSERT INTO qq_spend VALUES ('week', '0.0021', 30, 3, 1, 9.5)")
        db.execute("INSERT INTO qq_spend_receipt VALUES ('week', 'receipt')")
    original = old.read_bytes()
    assert export_budget(old, new) == (1, 1)
    with pytest.raises(FileExistsError):
        export_budget(old, new)
    assert old.read_bytes() == original
    with closing(sqlite3.connect(new)) as db:
        assert db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall() == [
            ("qq_spend",), ("qq_spend_receipt",),
        ]
        assert db.execute("SELECT * FROM qq_spend").fetchone() == ("week", "0.0021", 30, 3, 1, 9.5)
        assert db.execute("SELECT * FROM qq_spend_receipt").fetchone() == ("week", "receipt")
