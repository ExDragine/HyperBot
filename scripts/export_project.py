"""Build a relocatable source project. No dependency on the checkout at runtime."""

import argparse
import shutil
import tomllib
from collections.abc import Iterator
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
PROJECTS = ("bot", "harness")
COMMON = (
    "scripts/storage.py",
    "core/*.py", "core/contracts/**/*.py",
    "core/bridge/__init__.py", "core/bridge/wire.py", "core/bridge/endpoint.py", "core/bridge/files.py",
    "core/infrastructure/*.py", "core/infrastructure/rendering/*.py", "core/infrastructure/media/*.py",
    "models/**/*.py", "models/data/**/*.json", "templates/**/*",
    "core/providers/**/*.py", "core/decision/*.py", "core/application/news/schemas.py",
    "core/application/event_policy.py", "core/application/platform_event.py",
    "core/application/__init__.py", "core/application/news/__init__.py",
    "core/capabilities/__init__.py", "core/capabilities/agent_files.py",
    "core/capabilities/declarations.py", "core/capabilities/tool_rendering.py",
    *(f"core/application/qq/{name}.py" for name in (
        "__init__", "checkpoints", "group_turn", "metrics", "milky_tools", "platform_authorization",
        "private_turn", "qq_services", "qq_turn", "tool_policy",
    )),
)
ASSETS = {".py", ".md", ".json", ".html", ".css", ".js", ".svg", ".png", ".jpg", ".csv", ".txt", ".yaml", ".webp"}


def _checked(file: Path) -> Path:
    if file.is_symlink() or file.resolve() != file.absolute():
        raise ValueError(f"Unexpected linked source {file}")
    return file


def sources(role: str) -> Iterator[tuple[Path, Path]]:
    if role not in PROJECTS:
        raise ValueError(role)
    base = ROOT / "projects" / role
    for file in base.iterdir():
        if file.name in {
            "uv.lock", "pyproject.toml", "Dockerfile", "README.md", ".python-version", ".dockerignore", ".gitignore",
            ".env.example", "env.toml.example", "acp.env.example", "run.sh", "run.ps1",
        }:
            yield _checked(file), Path(file.name)
    with (base / "pyproject.toml").open("rb") as stream:
        manifest = tomllib.load(stream)["tool"]["hyperbot"]["export"]
    paths = {p for spec in (*COMMON, *manifest["include"]) for p in ROOT.glob(spec)}
    for file in sorted(paths):
        name = file.relative_to(ROOT)
        if file.name in {"mcp.json", "acp.json"}:
            continue
        if not file.is_file() or "__pycache__" in name.parts or any(part.startswith(".") for part in name.parts):
            continue
        if name.suffix not in ASSETS | {".sh", ".ps1", ".example"}:
            continue
        if name.as_posix() in manifest["exclude"]:
            continue
        yield _checked(file), name


def export(role: str, target: Path, archive: Path | None = None):
    # Never overlay a live deployment, credentials, stale modules or user state.
    if archive and archive.exists():
        raise FileExistsError(archive)
    target.mkdir(parents=True, exist_ok=True)
    if any(target.iterdir()):
        raise FileExistsError(f"Choose a new or empty output directory: {target}")
    exported = []
    for source, relative in sources(role):
        dest = target / relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, dest)
        exported.append(relative)
    if archive:
        with ZipFile(archive, "x", compression=ZIP_DEFLATED) as bundle:
            for relative in sorted(exported):
                bundle.write(target / relative, relative.as_posix())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", choices=PROJECTS)
    parser.add_argument("target", type=Path)
    parser.add_argument("--archive", type=Path, help="Also create a new standalone ZIP archive")
    args = parser.parse_args()
    export(args.project, args.target, args.archive)
