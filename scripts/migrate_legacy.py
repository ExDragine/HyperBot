"""Offline split of a trusted, stopped combined deployment. Never open the old DB for writing."""
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

from scripts.export_budget import export_budget
from scripts.storage import check, inventory, reject_link, snapshot, staging, validate_layout


def _attachment(value: str, source: Path) -> str:
    path = Path(value.replace("\\", "/"))
    if ".." in path.parts:
        raise ValueError("Attachment path traverses outside memory")
    if not path.is_absolute():
        path = source / path
    relative = path.relative_to(source / "cache" / "sandbox/memory")
    if len(relative.parts) < 3:
        raise ValueError("Unexpected attachment location")
    return str(Path("state/bot/sandbox/memory") / relative)


def _upgrade_copy(database: Path, source: Path, budget: Path):
    from core.infrastructure.database.engine import get_engine
    from core.infrastructure.database.migrate import upgrade_database

    with closing(sqlite3.connect(database)) as db:
        names = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not names.intersection({"message", "taskconfig", "group_settings"}):
            raise ValueError("Not a supported HyperBot message database")
        if names.intersection({"qq_spend", "qq_spend_receipt"}):
            if not {"qq_spend", "qq_spend_receipt"} <= names:
                raise ValueError("Incomplete legacy quota ledger")
            export_budget(database, budget)
            with db:
                db.execute("DROP TABLE qq_spend_receipt")
                db.execute("DROP TABLE qq_spend")
    engine = get_engine(f"sqlite:///{database.as_posix()}")
    try:
        upgrade_database(engine)
    finally:
        engine.dispose()
    with closing(sqlite3.connect(database)) as db, db:
        db.create_function("relocate", 1, lambda path: _attachment(path, source))
        try:
            db.execute("UPDATE messageattachment SET physical_path=relocate(physical_path)")
            db.execute("UPDATE attachment_gc SET physical_path=relocate(physical_path)")
        except sqlite3.OperationalError as exc:
            raise ValueError("Cannot map an attachment to the source sandbox/memory directory") from exc
        check(db)


def _copy_cache(source: Path, bot: Path, harness: Path) -> int:
    copied = 0
    for path, database in inventory(source, "harness", legacy=True):
        if database and path.name == "budget.db":
            raise ValueError("Unexpected standalone budget.db. Supply the original single-process backup.")
        rel = path.relative_to(source / "cache")
        if rel.parts[:2] == ("sandbox", "memory"):
            personal = len(rel.parts) == 4 and rel.name == "SOUL.md"
            if personal and not rel.parts[2].startswith("dm-"):
                continue  # Obsolete group placeholders must never become notebook content.
            target = (harness if personal else bot) / rel
        elif rel.parts[:2] in {("sandbox", "workspaces"), ("hyperbot", "groups")} or rel.parts[0] == "harness-tasks":
            target = harness / rel
        else:
            continue
        if target.exists():
            raise ValueError(f"Ambiguous migration destination: {rel}")
        target.parent.mkdir(parents=True, exist_ok=True)
        if database:
            snapshot(path, target)
        else:
            shutil.copy2(path, target)
        copied += 1
    return copied


def _split(source: Path, bot: Path, harness: Path):
    copied = 0
    databases = []
    for role in ("bot", "harness"):
        validate_layout(source, role, legacy=True)
    # The Harness inventory includes the combined sandbox. Visit it only once.
    for name in ("hyperbot.db", "frontier.db", "news.db"):
        if (source / "cache" / name).exists() or (source / "state" / name).exists():
            raise ValueError(f"Non-standard database location for {name}. Supply a legacy-layout backup.")
        original = source / name
        reject_link(original)
        if original.is_file():
            snapshot(original, bot / name)
            if name != "news.db":
                databases.append(bot / name)
            copied += 1
    if len(databases) > 1:
        raise ValueError("Both hyperbot.db and frontier.db exist. Supply a backup with the active database only.")
    for database in databases:
        _upgrade_copy(database, source, harness / "budget.db")
    copied += _copy_cache(source, bot, harness)
    if not copied:
        raise ValueError("No legacy data found. Expected the old project root, not its cache folder.")
    return copied


def _validate_budget(harness: Path):
    if (harness / "budget.db").exists():
        with closing(sqlite3.connect(harness / "budget.db")) as ledger:
            check(ledger)
            ledger.execute("SELECT key, usd, tokens, requests, unpriced, expires FROM qq_spend LIMIT 0")
            ledger.execute("SELECT key, token FROM qq_spend_receipt LIMIT 0")


def migrate(source: Path, root: Path):
    source = source.resolve(strict=True)
    root = root.resolve(strict=True)
    if root.is_relative_to(source / "cache") or source.is_relative_to(root / "state"):
        raise ValueError("Use separate source and state paths")
    with staging(root / "state") as tree:
        bot, harness = tree / "bot", tree / "harness"
        bot.mkdir()
        harness.mkdir()
        count = _split(source, bot, harness)
        _validate_budget(harness)
    print(f"Migrated {count} files and databases. Original data retained.")
