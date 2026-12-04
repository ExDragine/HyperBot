"""Present the task owner's query snapshot using one reusable A2UI row."""

import json
from collections.abc import Sequence

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from utils.markdown_rich import MAX_RICH_BLOCK_CHARS, MAX_UI_COMPONENTS
from utils.message_catalog import CATALOG_ID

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
                    "title": f"你的自动任务（{len(rows)} 个）",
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


def current_task_list(messages: Sequence[object], *, rich: bool) -> str:
    for message in reversed(messages):
        if isinstance(message, dict) and message.get("role") == "user":
            break
        if isinstance(message, HumanMessage) and not message.additional_kwargs.get("lc_source"):
            break
        if isinstance(message, ToolMessage) and message.name == "list_my_scheduled_tasks":
            if rich and message.status == "success" and isinstance(message.artifact, dict) and "tasks" in message.artifact:
                return task_list_source(message.artifact["tasks"], str(message.content))
            if message.status == "success" and isinstance(message.content, str):
                return message.content
            break
    return "本轮没有可展示的自动任务列表。"


def result_messages(messages: list, final, *, include_messages: bool, rich: bool) -> list:
    """Resolve the display request before the runtime discards intermediate tool messages."""
    if isinstance(final, AIMessage) and final.text.strip() == TASK_LIST_MARKER:
        rendered = final.model_copy(update={"content": current_task_list(messages, rich=rich)})
        return [rendered if item is final else item for item in messages] if include_messages else [rendered]
    return messages if include_messages else [final]
