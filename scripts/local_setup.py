"""Initialize the current checkout and optionally migrate a stopped installation."""
import argparse
import os
import sys
import tomllib
from pathlib import Path

from dotenv import dotenv_values

from core.infrastructure.configs import RuntimeConfig
from scripts.migrate_legacy import migrate
from scripts.storage import reject_link

PATH_KEYS = {"HYPERBOT_CONFIG", "HYPERBOT_DB_DIR", "HYPERBOT_NEWS_DB", "HARNESS_BUDGET_DB"}


def _read(path: Path):
    reject_link(path)
    return path.read_text(encoding="utf-8-sig")


def _env(project: Path):
    reject_link(project / ".env")
    return dotenv_values(project / ".env", interpolate=False, encoding="utf-8-sig")


def _validate_layout(project: Path, *, expected: str):
    reject_link(project)
    env = _env(project)
    if any(env.get(key) for key in PATH_KEYS) or env.get("HYPERBOT_STATE_DIR", "") != expected:
        raise ValueError(f"Custom paths in {project}. Use a standard-layout backup.")


def _inputs(root: Path, source: Path, import_config: bool):
    if (root / "state").exists():
        raise FileExistsError("Refusing to overwrite state/. Use an unused checkout.")
    if any(os.getenv(key) for key in PATH_KEYS | {"HYPERBOT_STATE_DIR"}):
        raise ValueError("Unset storage and config path overrides before migration")
    _validate_layout(source, expected="")
    if (root / ".env").exists() and root != source:
        _validate_layout(root, expected="state/bot")
    result = {}
    if import_config:
        result["env.toml"] = _read(source / "env.toml")
        if (source / ".env").exists():
            result[".env"] = _read(source / ".env").rstrip("\n") + "\nHYPERBOT_STATE_DIR=state/bot\n"
        if (source / "news.toml").is_file():
            result["news.toml"] = _read(source / "news.toml")
    return result


def _pending(root, source, imported):
    pending = {}
    for name in (".env", "env.toml", "news.toml", "mcp.json"):
        path = root / name
        reject_link(path)
        if path.exists():
            if name in imported and source != root and _read(path) != imported[name]:
                raise FileExistsError(f"Refusing to overwrite {name}. Use a clean checkout for configuration import.")
            continue
        if name in imported:
            pending[name] = imported[name]
        else:
            pending[name] = "{}\n" if name == "mcp.json" else _read(root / (name + ".example"))
    return pending


def _backup_env(root: Path):
    # In-place migration needs a new state path. Save the exact old file first.
    backup = root / ".env.pre-migration"
    reject_link(backup)
    if not backup.exists():
        with backup.open("xb") as out:
            out.write((root / ".env").read_bytes())
    elif backup.read_bytes() != (root / ".env").read_bytes():
        raise FileExistsError("Existing .env.pre-migration differs; preserve it before retrying")


def setup(root: Path, source: Path | None = None, import_config: bool = False):
    if import_config and not source:
        raise ValueError("-ImportConfig requires -MigrateFrom")
    root = root.resolve(strict=True)
    if source:
        source = source.resolve(strict=True)
    elif not (root / "state").exists() and any(
        (root / path).exists() for path in ("hyperbot.db", "frontier.db", "news.db", "cache/sandbox",
                                          "cache/harness-tasks", "cache/hyperbot/groups")
    ):
        raise ValueError("Legacy data found. Stop the old Bot, back up the project and run setup.ps1 -MigrateFrom .")
    imported = _inputs(root, source, import_config) if source else {}
    pending = _pending(root, source, imported)
    if source:
        raw = pending["env.toml"] if "env.toml" in pending else _read(root / "env.toml")
        config = RuntimeConfig.from_mapping(tomllib.loads(raw), nickname="migration")
        if config.HARNESS.state_dir != "state/harness":
            raise ValueError("Migration requires harness.state_dir=state/harness")
        if root == source and (root / ".env").exists():
            _backup_env(root)
        migrate(source, root)
        if root == source and (root / ".env").exists():
            with (root / ".env").open("a", encoding="utf8") as out:
                out.write("\nHYPERBOT_STATE_DIR=state/bot\n")
    for name, text in pending.items():
        with (root / name).open("x", encoding="utf8") as out:
            out.write(text)
    print("Ready. Check MILKY_CLIENTS and SUPERUSERS in .env, models and keys in env.toml. Run start.ps1.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--migrate-from", type=Path)
    parser.add_argument("--import-config", action="store_true")
    args = parser.parse_args()
    try:
        setup(Path.cwd(), args.migrate_from, args.import_config)
    except Exception as exc:
        message = str(exc) if type(exc) in {FileExistsError, FileNotFoundError, ValueError, RuntimeError} else type(exc).__name__
        sys.exit(f"Setup failed: {message}")
