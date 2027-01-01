"""Copy only the two historical quota tables from an offline QQ database into a fresh Harness ledger."""

import argparse
import sqlite3
from contextlib import closing
from pathlib import Path

from core.infrastructure.budget_schema import LEDGER_SCHEMA


def export_budget(source: Path, target: Path) -> tuple[int, int]:
    uri = source.resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as old, closing(sqlite3.connect(":memory:")) as ledger:
        old.execute("BEGIN")
        ledger.execute("PRAGMA foreign_keys=ON")
        for statement in LEDGER_SCHEMA:
            ledger.execute(statement)
        with ledger:
            rows = old.execute("SELECT key, usd, tokens, requests, unpriced, expires FROM qq_spend")
            counters = ledger.executemany("INSERT INTO qq_spend VALUES (?,?,?,?,?,?)", rows).rowcount
            rows = old.execute("SELECT key, token FROM qq_spend_receipt")
            receipts = ledger.executemany("INSERT INTO qq_spend_receipt VALUES (?,?)", rows).rowcount
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as out:
            out.write(ledger.serialize())
    return counters, receipts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    args = parser.parse_args()
    counters, receipts = export_budget(args.source, args.target)
    print(f"Exported {counters} counters and {receipts} receipts.")
