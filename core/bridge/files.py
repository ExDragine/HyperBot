"""Transfer only scoped bytes. A peer's filesystem paths are never local paths."""

import asyncio
from base64 import b64decode, b64encode
from dataclasses import replace
from pathlib import Path, PurePosixPath
from urllib.parse import urlparse

from core.application.qq.milky_tools import binary_kwargs_from_uri
from core.contracts.agent_context import AgentContext
from core.contracts.runtime import AgentRuntimeResult

MAX_BYTES = 100 * 1024 * 1024
FILE_FIELDS = ("path_or_url", "file_uri", "image_uri")


def attachment_path(root: Path, key: str, virtual: str) -> Path:
    prefix = f"/memory/{key}/"
    if not virtual.startswith(prefix) or "\\" in virtual:
        raise PermissionError("Invalid attachment scope")
    parts = virtual.removeprefix(prefix).split("/")
    if len(parts) < 2 or parts[0] not in {"images", "audio", "videos", "files"}:
        raise PermissionError("Not an attachment")
    target = root
    for part in (key, *parts):
        if part in ("", ".", "..") or ":" in part or "\0" in part:
            raise PermissionError("Invalid attachment name")
        target = target / part
        if target.is_symlink() or target.is_junction():
            raise PermissionError("Linked attachment")
    if root.is_symlink() or root.is_junction() or not target.resolve().is_relative_to(root.resolve()):
        raise PermissionError("Outside attachment mount")
    return target


def read_bytes(path: Path) -> bytes:
    if not path.is_file() or path.stat().st_size > MAX_BYTES:
        raise ValueError("Unavailable or oversized file")
    with path.open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("File grew during transfer")
    return data


def receive(root: Path, key: str, virtual: str, encoded: str):
    target = attachment_path(root, key, virtual)
    raw = b64decode(encoded, validate=True)
    if len(raw) > MAX_BYTES:
        raise ValueError("Oversized attachment")
    target.parent.mkdir(exist_ok=True, parents=True)
    with target.open("xb") as file:
        file.write(raw)


async def upload(args: dict, ctx: AgentContext):
    for field in FILE_FIELDS:
        value = args.get(field)
        if not value or urlparse(value).scheme in ("http", "https", "base64"):
            continue
        source = binary_kwargs_from_uri(value, virtual_roots=ctx.virtual_roots, blocked_paths=ctx.blocked_virtual_paths)
        path = Path(source["path"])
        raw = await asyncio.to_thread(read_bytes, path)
        return {"field": field, "name": path.name, "data": b64encode(raw).decode("ascii")}
    return None


def bind_upload(args: dict, payload: dict | None, root: Path) -> dict:
    """Map a validated outbound upload to a one-call scratch mount on the host."""
    values = dict(args)
    for field in FILE_FIELDS:
        value = values.get(field)
        if not value or urlparse(value).scheme in ("http", "https", "base64"):
            continue
        if not payload or field != payload["field"]:
            raise PermissionError("Host-local paths are forbidden")
        name = payload["name"]
        if not name or name != PurePosixPath(name).name or name in (".", "..") or ":" in name or "\\" in name:
            raise PermissionError("Invalid upload filename")
        raw = b64decode(payload["data"], validate=True)
        if len(raw) > MAX_BYTES:
            raise ValueError("Oversized upload")
        (root / name).write_bytes(raw)
        values[field] = "/" + name
    return values


async def inline_artifacts(result: AgentRuntimeResult, roots: tuple[Path, ...]) -> AgentRuntimeResult:
    items = []
    for item in result.artifacts:
        if item.path:
            path = Path(item.path).resolve()
            if not any(path.is_relative_to(root.resolve()) for root in roots):
                raise PermissionError("Untrusted artifact path")
            item = replace(item, data=await asyncio.to_thread(read_bytes, path), path=None)
        items.append(item)
    return replace(result, artifacts=tuple(items))
