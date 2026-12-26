"""DeepSeek hosted OCR for files already present in the current workspace."""

import json
from typing import Annotated

from pydantic import Field
from pydantic_ai.workspaces import Workspace

from utils.agent_context import EMPTY_CONTEXT, AgentContext
from utils.milky_tools import resolve_virtual_path
from utils.tool_registry import ToolFailure, tool

from ..media import DeepSeekMediaError, ocr_file


def _failure(code: str) -> ToolFailure:
    return ToolFailure(json.dumps({"status": "error", "code": code}, ensure_ascii=False))


@tool
async def deepseek_ocr(
    file_path: Annotated[str, Field(min_length=1, max_length=2048)],
    purpose: Annotated[str, Field(pattern="^(text_recognition|rich_layout_recognition)$")] = "text_recognition",
    context: AgentContext = EMPTY_CONTEXT,
    workspace: Workspace | None = None,
) -> str:
    """Upload a workspace or /memory file to DeepSeek OCR and return page results.

    The file must already be available in the current agent virtual filesystem.
    Use rich_layout_recognition when charts or images inside a document matter.
    """
    from utils.agents.harness_workspace import HarnessWorkspace, normalize_virtual_path
    from utils.agents.qq_turn import service_tool_allowed, turn_for_chat

    if not service_tool_allowed("deepseek_ocr", context, turn_for_chat(context.group_id)):
        return _failure("permission_denied")
    if not isinstance(workspace, Workspace):
        return _failure("permission_denied")
    backend = workspace.backend
    if not isinstance(backend, HarnessWorkspace) or backend.notebook:
        return _failure("permission_denied")
    try:
        virtual = normalize_virtual_path(file_path.strip())
        path = resolve_virtual_path(virtual, context.virtual_roots, blocked_paths=context.blocked_virtual_paths)
        if path is None:
            return _failure("file_not_found")
        # Only upload from the same mount authorized by both the QQ context and this run.
        prefix, root = "/", backend.root
        if virtual.startswith("/memory/"):
            prefix, root = f"/memory/{backend.memory.name}/", backend.memory
        if virtual.startswith("/skills/") or not virtual.startswith(prefix) or root / virtual[len(prefix):] != path:
            return _failure("invalid_file_path")
        data = await workspace.read_bytes(virtual)
    except (OSError, ValueError):
        return _failure("invalid_file_path")
    try:
        result = await ocr_file(data, path.name, purpose=purpose)
    except (OSError, DeepSeekMediaError) as exc:
        return _failure(getattr(exc, "code", "ocr_failed"))
    return json.dumps({"status": "success", **result}, ensure_ascii=False, separators=(",", ":"))


__all__ = ["deepseek_ocr"]
