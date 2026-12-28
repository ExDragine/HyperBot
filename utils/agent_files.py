"""Resolve tool file sources against trusted mounts, independently of QQ transport."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from pydantic_ai.workspaces import Workspace

    from utils.agent_context import AgentContext


def resolve_local_path(source: str, root_dir: str | None = None) -> Path | None:
    """Resolve *source* to an existing :class:`Path`.

    When *root_dir* is given, *source* MUST stay inside that sandbox —
    otherwise ``None`` is returned.  Absolute paths without *root_dir* are
    rejected for the same reason.
    """
    if root_dir:
        root = Path(root_dir).resolve()
        normalized = source.lstrip("/")
        candidate = (root / normalized).resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            return None
        if candidate.is_file():
            return candidate
        return None

    path = Path(source)
    if path.is_absolute():
        return None
    resolved = path.resolve()
    if resolved.is_file():
        return resolved
    return None


def resolve_virtual_path(source: str, virtual_roots: Mapping[str, str], *, blocked_paths=()) -> Path | None:
    """Resolve an agent virtual path against its explicitly mounted roots.

    Routes use the same virtual prefixes as the Harness workspace. The longest
    matching route wins, and reserved mounts cannot fall through to the default
    workspace route.
    """
    raw = source.strip()
    if not raw:
        return None
    virtual_path = raw if raw.startswith("/") else f"/{raw}"

    normalized_routes: list[tuple[str, Path]] = []
    for prefix, root_dir in virtual_roots.items():
        normalized_prefix = f"/{prefix.strip('/')}" if prefix != "/" else "/"
        if normalized_prefix != "/":
            normalized_prefix += "/"
        normalized_routes.append((normalized_prefix, Path(root_dir).resolve()))

    for prefix, root in sorted(normalized_routes, key=lambda item: len(item[0]), reverse=True):
        if prefix == "/":
            if virtual_path.startswith(("/memory/", "/skills/")):
                continue
            relative = virtual_path.lstrip("/")
        elif virtual_path.startswith(prefix):
            relative = virtual_path[len(prefix) :]
        else:
            continue

        candidate = (root / relative).resolve()
        try:
            canonical = prefix + candidate.relative_to(root).as_posix()
        except ValueError:
            return None
        if any(canonical == blocked or (blocked.endswith("/") and canonical.startswith(blocked)) for blocked in blocked_paths):
            return None
        return candidate if candidate.is_file() else None
    return None


def resolve_context_file(source: str, context: AgentContext) -> Path | None:
    """Use the mounts and withdrawal restrictions of the same authenticated turn."""
    return resolve_virtual_path(source, context.virtual_roots, blocked_paths=context.blocked_virtual_paths)


class UploadFileError(Exception):
    """Report a stable refusal without exposing host filesystem details."""

    def __init__(self, code: Literal["permission_denied", "file_not_found", "invalid_file_path"]):
        super().__init__(code)
        self.code = code


async def read_for_upload(source: str, context: AgentContext, workspace: Workspace | None) -> tuple[bytes, str]:
    """Require both a host mount and permission to read the same file in the active SDK workspace."""
    from pydantic_ai.workspaces import Workspace

    from utils.agents.harness_workspace import HarnessWorkspace, normalize_virtual_path

    if not isinstance(workspace, Workspace):
        raise UploadFileError("permission_denied")
    backend = workspace.backend
    if not isinstance(backend, HarnessWorkspace) or backend.notebook:
        raise UploadFileError("permission_denied")
    try:
        virtual = normalize_virtual_path(source.strip())
        path = resolve_context_file(virtual, context)
        if path is None:
            raise UploadFileError("file_not_found")
        prefix, root = "/", backend.root
        if virtual.startswith("/memory/"):
            prefix, root = f"/memory/{backend.memory.name}/", backend.memory
        if virtual.startswith("/skills/") or not virtual.startswith(prefix) or root / virtual[len(prefix):] != path:
            raise UploadFileError("invalid_file_path")
        return await workspace.read_bytes(virtual), path.name
    except (OSError, ValueError) as exc:
        raise UploadFileError("invalid_file_path") from exc
