"""Present the task owner's query snapshot using one reusable A2UI row."""

import json
from collections.abc import Sequence
from typing import TYPE_CHECKING

from core.infrastructure.rendering.markdown_rich import MAX_RICH_BLOCK_CHARS, MAX_UI_COMPONENTS
from core.infrastructure.rendering.message_catalog import CATALOG_ID

if TYPE_CHECKING:
    from core.contracts.transcript import TurnMessage

TASK_LIST_MARKER = "[[我的自动任务]]"


def task_list_source(rows: list[dict[str, str]], fallback: str) -> str:
    if not rows or len(rows) + 1 > MAX_UI_COMPONENTS:
        return fallback
    message = {
        "version": "1.0",
        "createSurface": {
            "surfaceId": "scheduled-tasks",
            "catalogId": CATALOG_ID,
            "components": [
                {
                    "id": "root",
                    "component": "Document",
                    "title": f"自动任务（{len(rows)} 项）",
                    "children": {"path": "/tasks", "componentId": "task"},
                },
                {
                    "id": "task",
                    "component": "Item",
                    "title": {"@path": "name"},
                    "meta": {"@path": "status"},
                    "description": {"@path": "detail"},
                },
            ],
            "dataModel": {"tasks": rows},
        },
    }
    body = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
    return f"```a2ui-json\n{body}\n```" if len(body) <= MAX_RICH_BLOCK_CHARS else fallback


def current_task_list(messages: Sequence[TurnMessage | dict], *, rich: bool) -> str:
    for message in reversed(messages):
        if isinstance(message, dict):
            if message.get("role") == "user":
                break
            continue
        if message.role == "user" and not message.context_source:
            break
        if message.role != "tool" or message.name != "list_my_scheduled_tasks":
            continue
        if message.status != "success":
            break
        if rich and isinstance(message.artifact, dict) and "tasks" in message.artifact:
            return task_list_source(message.artifact["tasks"], str(message.content))
        if isinstance(message.content, str):
            return message.content
        break
    return "本轮没有可展示的自动任务列表。"


def result_messages(messages: list, final, *, include_messages: bool, rich: bool) -> list:
    """Resolve the display request before the runtime discards intermediate tool messages."""
    if getattr(final, "role", None) == "assistant" and getattr(final, "text", "").strip() == TASK_LIST_MARKER:
        rendered = final.model_copy(update={"content": current_task_list(messages, rich=rich)})
        return [rendered if item is final else item for item in messages] if include_messages else [rendered]
    return messages if include_messages else [final]
