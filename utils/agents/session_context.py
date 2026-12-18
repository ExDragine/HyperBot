"""Limit model-facing QQ dialogue history by complete turns."""

import json
import math

from langchain.agents.middleware import AgentMiddleware

from .context_tokens import message_tokens, tool_tokens
from .usage import current_input_margin

QQ_TRIGGER_ID_PREFIX = "qq:session:trigger:"


def history_budget(settings, profile, *, reserved_tokens: int = 0) -> int:
    window = (profile or {}).get("max_input_tokens")
    if isinstance(window, int) and window > 0:
        return max(0, min(settings.history_max_tokens, int(window * settings.history_window_fraction), window - reserved_tokens))
    return min(settings.history_max_tokens, 8000)


def compact_history(messages, current):
    """Project personal turns for the model only. Preserve late replies, quotes and shared identity."""
    current_blocks = current.get("content")
    if isinstance(current_blocks, str):
        current_blocks = [{"text": current_blocks.partition("\n")[0]}]
    late = set()
    if isinstance(current_blocks, list) and current_blocks and isinstance(current_blocks[0], dict):
        try:
            envelope = json.loads(current_blocks[0].get("text", ""))
            late = {r["reply_row_id"] for r in envelope["session"]["replies_delivered_after_trigger"]}
        except (KeyError, TypeError, ValueError):
            pass
    projected = []
    for message in messages:
        if isinstance(message, dict) and (message.get("id") or "").startswith("qq:session:turn:"):
            try:
                data = json.loads(message["content"])
                trigger = data["trigger"]
                if (data.get("turn_status") == "settled" and not data.get("own_messages")
                        and not trigger.get("attachments") and not trigger.get("quote")
                        and data["reply_receipt"]["reply_row_id"] not in late):
                    text = f"[{trigger['time_ms']} #{trigger['message_id']}] {trigger['content']}"
                else:
                    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
                message = {**message, "content": text}
            except (KeyError, TypeError, ValueError, AttributeError):
                pass  # Legacy unstructured inputs are still valid messages.
        projected.append(message)
    return projected


def recent_complete_turns(messages, max_tokens: int, model: str = ""):
    """Retain complete dialogue turns without replaying earlier skill instructions."""
    turns = []
    for message in messages:
        role = message.get("role") if isinstance(message, dict) else getattr(message, "type", None)
        metadata = (
            message.get("additional_kwargs", {}) if isinstance(message, dict)
            else getattr(message, "additional_kwargs", {})
        )
        if metadata.get("lc_source") == "pinned_skill":
            continue
        if role in {"user", "human"}:
            turns.append([])
        if turns:
            turns[-1].append(message)
    chosen = []
    remaining = max_tokens
    for turn in reversed(turns):
        tokens = sum(message_tokens(item, model) for item in turn)
        if tokens > remaining:
            break
        chosen.append(turn)
        remaining -= tokens
    return [message for turn in reversed(chosen) for message in turn]


class SessionHistory:
    def __init__(self, current_id, settings, profile, model=""):
        self.model = model
        self.current_id = current_id
        self.settings = settings
        self.profile = profile

    def _request(self, request):
        messages = request.messages
        cutoff = next((index for index, message in enumerate(messages) if message.id == self.current_id), None)
        if cutoff is None:
            return request
        current = messages[cutoff:]
        reserved = sum(message_tokens(item, self.model) for item in current)
        if request.system_message is not None:
            reserved += message_tokens(request.system_message, self.model)
        reserved += tool_tokens(request.tools, self.model)
        margin = current_input_margin(self.model)
        budget = history_budget(self.settings, self.profile, reserved_tokens=math.ceil(reserved * margin) + 4096)
        budget = int(budget / margin)
        history = recent_complete_turns(messages[:cutoff], budget, self.model)
        shared = [item for item in history if (item.id or "").startswith("qq:group:turn:")]
        if shared:
            from utils.database.qq_sessions import qq_session_metrics

            qq_session_metrics["group_model_calls"] += 1
            qq_session_metrics["group_history_tokens_estimated"] += sum(
                message_tokens(item, self.model) for item in shared
            )
        return request.override(messages=[*history, *current])


class SessionHistoryMiddleware(SessionHistory, AgentMiddleware):
    def wrap_model_call(self, request, handler):
        return handler(self._request(request))

    async def awrap_model_call(self, request, handler):
        return await handler(self._request(request))
