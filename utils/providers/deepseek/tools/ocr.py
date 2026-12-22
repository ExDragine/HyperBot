"""DeepSeek hosted OCR for files already present in the current workspace."""

import json
from typing import Annotated

from pydantic import Field

from utils.agent_context import EMPTY_CONTEXT, AgentContext
from utils.milky_tools import resolve_virtual_path
from utils.tool_registry import ToolFailure, tool

from ..media import DeepSeekMediaError, ocr_file


@tool
async def deepseek_ocr(
    file_path: Annotated[str, Field(min_length=1, max_length=2048)],
    purpose: Annotated[str, Field(pattern="^(text_recognition|rich_layout_recognition)$")] = "text_recognition",
    context: AgentContext = EMPTY_CONTEXT,
) -> str:
    """Use DeepSeek OCR on a workspace or /memory file and return page results.

    The file must already be available in the current agent virtual filesystem.
    Use rich_layout_recognition when charts or images inside a document matter.
    """
    roots = context.virtual_roots
    try:
        path = resolve_virtual_path(file_path, roots, blocked_paths=context.blocked_virtual_paths)
    except (OSError, ValueError):
        return ToolFailure(json.dumps({"status": "error", "code": "invalid_file_path"}, ensure_ascii=False))
    if path is None or not path.is_file():
        return ToolFailure(json.dumps({"status": "error", "code": "file_not_found"}, ensure_ascii=False))
    try:
        result = await ocr_file(path.read_bytes(), path.name, purpose=purpose)
    except (OSError, DeepSeekMediaError) as exc:
        return ToolFailure(json.dumps({"status": "error", "code": getattr(exc, "code", "ocr_failed")}, ensure_ascii=False))
    return json.dumps({"status": "success", **result}, ensure_ascii=False, separators=(",", ":"))


__all__ = ["deepseek_ocr"]
