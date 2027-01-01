"""Decode provider evidence without loading the model SDK."""

from .chat import DEEPSEEK_WEB_TOOLS


def _messages_web_calls(blocks):
    calls = {
        block.get("id"): block for block in blocks
        if isinstance(block, dict) and block.get("type") == "server_tool_use" and block.get("name") in DEEPSEEK_WEB_TOOLS
    }
    for result in blocks:
        if not isinstance(result, dict) or result.get("type") not in {"web_search_tool_result", "web_fetch_tool_result"}:
            continue
        call = calls.get(result.get("tool_use_id"))
        if call is None or not isinstance(raw_action := call.get("input"), dict):
            continue
        action = {**raw_action, "type": raw_action.get("action")}
        record = {"kind": call.get("kind"), "action": action}
        content = result.get("content")
        entries = content if isinstance(content, list) else [content]
        entries = [item for item in entries if isinstance(item, dict)]
        if error := next((item["error_code"] for item in entries if item.get("error_code")), None):
            yield {**record, "status": "failed", "error": {"code": error}}
        elif result["type"] == "web_search_tool_result":
            action["sources"] = [
                {**item, "published_at": item.get("published_at") or item.get("page_age")}
                for item in entries if item.get("type") == "web_search_result"
            ]
            yield {**record, "status": "completed"}
        elif isinstance(content, dict) and content.get("type") == "web_fetch_result":
            page = {key: content[key] for key in ("url", "published_at") if key in content}
            if isinstance(document := content.get("content"), dict):
                page["title"] = document.get("title")
            yield {**record, "status": "completed", "page": page}


def deepseek_web_calls(message):
    """Read search and page records across the DeepSeek wire protocols."""
    content = getattr(message, "content", None)
    if isinstance(content, list):
        yield from (block for block in content if isinstance(block, dict) and block.get("type") == "web_search_call")
        yield from _messages_web_calls(content)
