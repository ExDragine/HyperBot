"""Offline snapshot and restore for one local HyperBot deployment. Stop the service first."""
import argparse
import hashlib
import json
import shutil
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path

DATABASES = {"bot": ("hyperbot.db", "frontier.db", "news.db"), "harness": ("budget.db",)}
FOLDERS = {"bot": ("sandbox",), "harness": ("sandbox", "hyperbot", "harness-tasks")}


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def check(db: sqlite3.Connection) -> None:
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)] or db.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("SQLite integrity check failed")


def snapshot(source: Path, target: Path) -> None:
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src, closing(sqlite3.connect(target)) as dst:
        src.backup(dst)
        check(dst)
        dst.execute("PRAGMA journal_mode=DELETE")


def reject_link(path: Path) -> None:
    if path.is_symlink() or path.is_junction():
        raise ValueError(f"Refusing linked path: {path}")


def files(root: Path):
    reject_link(root)
    for item in root.iterdir():
        reject_link(item)
        if item.is_dir():
            yield from files(item)
        elif item.is_file():
            yield item
        else:
            raise ValueError(f"Unsupported file: {item}")


@contextmanager
def staging(destination: Path):
    reject_link(destination)
    if destination.exists():
        raise FileExistsError(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        tree = Path(tmp) / "tree"
        tree.mkdir()
        yield tree
        if destination.exists():
            raise FileExistsError(destination)
        tree.rename(destination)


def inventory(root: Path, role: str, legacy: bool):
    for name in DATABASES[role]:
        source = root / name
        reject_link(source)
        if source.is_file():
            yield source, True
    base = root / "cache" if legacy else root
    reject_link(base)
    for name in FOLDERS[role]:
        folder = base / name
        reject_link(folder)
        if not folder.exists():
            continue
        for source in files(folder):
            # Uploaded .db files are user objects. Only open known task stores.
            task = name == "harness-tasks"
            if task and source.name.endswith((".db-wal", ".db-shm", ".db-journal")):
                if not source.with_name(source.name.rsplit("-", 1)[0]).is_file():
                    raise ValueError("Orphaned SQLite sidecar")
                continue
            yield source, task and source.name in {"steps.db", "questions.db"}
    if legacy and role == "harness":
        budget = base / "budget.db"
        reject_link(budget)
        if budget.is_file():
            yield budget, True


def _legacy_project(root: Path) -> bool:
    # Some checkouts retain an unrelated top-level sandbox. The old Bot used cache/sandbox.
    if (root / "cache/sandbox").is_dir():
        return True
    # A Bot that never received attachments may only have its settings and database.
    return (
        (root / "env.toml").is_file()
        and any((root / name).is_file() for name in DATABASES["bot"])
        and not any((root / "sandbox" / name).exists() for name in ("memory", "workspaces"))
    )


def validate_layout(root: Path, role: str, legacy: bool) -> None:
    # Both services use sandbox/. A role typo must not produce a plausible partial snapshot.
    other = "bot" if role == "harness" else "harness"
    if not legacy and any((root / name).is_file() for name in DATABASES[other]):
        raise ValueError("Unexpected database for this role. Check the service and state directory")
    if not legacy and any((root / "cache" / name).exists() for name in FOLDERS[role]):
        raise ValueError("Legacy layout detected. Use --legacy from the project directory")
    if legacy and (root / "sandbox").is_dir() and not _legacy_project(root):
        raise ValueError(
            f"Cannot identify the legacy project root at {root}. Select the old project directory "
            "containing cache/sandbox, not cache/ or a state directory. Do not delete sandbox/."
        )
    databases = [root / name for name in DATABASES[role]]
    if legacy and role == "harness":
        databases.append(root / "cache/budget.db")
    for database in databases:
        if not database.is_file() and any(
            database.with_name(database.name + suffix).exists() for suffix in ("-wal", "-shm", "-journal")
        ):
            raise ValueError(f"Missing database for SQLite sidecars: {database.name}")


def backup(role: str, root: Path, destination: Path, *, legacy: bool = False):
    root = root.resolve(strict=True)
    validate_layout(root, role, legacy)
    if destination.resolve().is_relative_to(root):
        raise ValueError("Choose a backup location outside the source")
    with staging(destination) as tree:
        manifest = {}
        for source, database in inventory(root, role, legacy):
            relative = source.relative_to(root)
            target = tree / "payload" / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            if database:
                snapshot(source, target)
            else:
                shutil.copy2(source, target)
                if digest(source) != digest(target):
                    raise ValueError("File changed during backup")
            manifest[relative.as_posix()] = digest(target)
        if not manifest:
            raise ValueError("No deployment data found")
        (tree / "manifest.json").write_text(json.dumps({
            "version": 1, "role": role, "legacy": legacy, "files": manifest,
        }, indent=2), encoding="utf8")


def restore(role: str, source: Path, destination: Path):
    source = source.resolve(strict=True)
    if destination.resolve().is_relative_to(source):
        raise ValueError("Restore outside the snapshot")
    metadata = source / "manifest.json"
    reject_link(metadata)
    manifest = json.loads(metadata.read_text(encoding="utf8"))
    if manifest["version"] != 1 or manifest["role"] != role or not manifest["files"]:
        raise ValueError("Invalid backup version, role or inventory")
    payload = source / "payload"
    reject_link(payload)
    with staging(destination) as tree:
        actual = {}
        for path, database in inventory(payload, role, manifest["legacy"]):
            relative = path.relative_to(payload)
            target = tree / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
            actual[relative.as_posix()] = digest(target)
            if database:
                with closing(sqlite3.connect(target.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
                    check(db)
        if actual != manifest["files"] or len(actual) != sum(1 for _ in files(payload)):
            raise ValueError("Backup contents do not match manifest")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("backup", "restore"))
    parser.add_argument("role", choices=DATABASES)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--legacy", action="store_true", help="Backup from a project using cache/ and root databases")
    args = parser.parse_args()
    if args.action == "backup":
        backup(args.role, args.source, args.destination, legacy=args.legacy)
    else:
        if args.legacy:
            parser.error("Restore detects legacy layout from the manifest")
        restore(args.role, args.source, args.destination)


if __name__ == "__main__":
    main()
