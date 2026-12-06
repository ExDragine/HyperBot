"""Limit model-facing QQ dialogue history by complete turns."""

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages.utils import count_tokens_approximately

QQ_TRIGGER_ID_PREFIX = "qq:session:trigger:"


def history_budget(settings, profile, *, reserved_tokens: int = 0) -> int:
    window = (profile or {}).get("max_input_tokens")
    if isinstance(window, int) and window > 0:
        return max(0, min(settings.history_max_tokens, int(window * settings.history_window_fraction), window - reserved_tokens))
    return min(settings.history_max_tokens, 8000)


def recent_complete_turns(messages, max_tokens: int):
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
        tokens = count_tokens_approximately(turn)
        if tokens > remaining:
            break
        chosen.append(turn)
        remaining -= tokens
    return [message for turn in reversed(chosen) for message in turn]


class SessionHistoryMiddleware(AgentMiddleware):
    def __init__(self, current_id, settings, profile):
        self.current_id = current_id
        self.settings = settings
        self.profile = profile

    def _request(self, request):
        messages = request.messages
        cutoff = next((index for index, message in enumerate(messages) if message.id == self.current_id), None)
        if cutoff is None:
            return request
        current = messages[cutoff:]
        reserved = count_tokens_approximately(current)
        if request.system_message is not None:
            reserved += count_tokens_approximately([request.system_message])
        reserved += sum(len(str(getattr(tool, "args", tool))) for tool in request.tools) // 3 + 4096
        budget = history_budget(self.settings, self.profile, reserved_tokens=reserved)
        history = recent_complete_turns(messages[:cutoff], budget)
        shared = [item for item in history if (item.id or "").startswith("qq:group:turn:")]
        if shared:
            from utils.database.qq_sessions import qq_session_metrics

            qq_session_metrics["group_model_calls"] += 1
            qq_session_metrics["group_history_tokens_estimated"] += count_tokens_approximately(shared)
        return request.override(messages=[*history, *current])

    def wrap_model_call(self, request, handler):
        return handler(self._request(request))

    async def awrap_model_call(self, request, handler):
        return await handler(self._request(request))
