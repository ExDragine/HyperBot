"""DeepSeek hosted OCR for files already present in the current workspace."""

import json
from typing import Annotated

from pydantic import Field
from pydantic_ai.workspaces import Workspace

from core.capabilities.agent_files import UploadFileError, read_for_upload
from core.capabilities.tool_registry import ToolFailure, tool
from core.contracts.agent_context import EMPTY_CONTEXT, AgentContext
from core.providers.deepseek.media import DeepSeekMediaError, ocr_file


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
    from core.application.qq.qq_turn import service_tool_allowed, turn_for_chat

    if not service_tool_allowed("deepseek_ocr", context, turn_for_chat(context.group_id)):
        return _failure("permission_denied")
    try:
        data, name = await read_for_upload(file_path, context, workspace)
    except UploadFileError as exc:
        return _failure(exc.code)
    try:
        result = await ocr_file(data, name, purpose=purpose)
    except (OSError, DeepSeekMediaError) as exc:
        return _failure(getattr(exc, "code", "ocr_failed"))
    return json.dumps({"status": "success", **result}, ensure_ascii=False, separators=(",", ":"))


__all__ = ["deepseek_ocr"]
