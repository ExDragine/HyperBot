"""Resolve tool file sources against trusted mounts, independently of QQ transport."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from core.file_paths import resolve_context_file

if TYPE_CHECKING:
    from pydantic_ai.workspaces import Workspace

    from core.contracts.agent_context import AgentContext


class UploadFileError(Exception):
    """Report a stable refusal without exposing host filesystem details."""

    def __init__(self, code: Literal["permission_denied", "file_not_found", "invalid_file_path"]):
        super().__init__(code)
        self.code = code


async def read_for_upload(source: str, context: AgentContext, workspace: Workspace | None) -> tuple[bytes, str]:
    """Require both a host mount and permission to read the same file in the active SDK workspace."""
    from pydantic_ai.workspaces import Workspace

    from core.runtime.harness_workspace import HarnessWorkspace, normalize_virtual_path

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
