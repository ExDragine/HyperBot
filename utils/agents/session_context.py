"""Limit model-facing QQ dialogue history by complete turns."""

import json
import math

from hyperbot import GroupContext, SessionKey, SessionWindow
from hyperbot.core import digest
from pydantic_ai import Conversation
from pydantic_ai import messages as pai

from .context_tokens import message_tokens, text_tokens, tool_tokens
from .group_turn import GroupRun
from .transcript import TurnMessage
from .usage import current_input_margin

QQ_TRIGGER_ID_PREFIX = "qq:session:trigger:"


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


class QqHistory:
    """Map approved QQ records to native history, isolated from this turn's receipts."""

    def __init__(self, conversation: Conversation, window: SessionWindow, model: str, topic: GroupContext | None = None):
        self.conversation = conversation
        self.window = window
        self.model = model
        self.topic = topic
        self.quoted_id = f"qq:group:turn:{topic.quoted_id}" if topic and topic.quoted_id else None

    def prepare(self, parts, request):
        history = [
            TurnMessage(
                type="human" if isinstance(part, pai.UserPromptPart) else "ai",
                content=part.content, id=f"qq:group:turn:{part.source_id}" if self.topic else part.source_id,
            )
            for part in parts
        ]
        reserved = sum(message_tokens(item, self.model) for item in request.messages)
        if summary := getattr(getattr(request, "compaction", None), "content", None):
            reserved += text_tokens(summary, self.model)
        reserved += message_tokens(request.system_message, self.model) + tool_tokens(request.tools, self.model)
        margin = current_input_margin(self.model)
        history = self.window.select(
            history, starts_turn=lambda item: item.type == "human", tokens=lambda item: message_tokens(item, self.model),
            reserved_tokens=math.ceil(reserved * margin) + 4096, margin=margin,
            preferred=(lambda item: item.id == self.quoted_id) if self.quoted_id else None,
        )
        shared = [item for item in history if (item.id or "").startswith("qq:group:turn:")]
        if shared:
            from utils.database.qq_sessions import qq_session_metrics

            qq_session_metrics["group_model_calls"] += 1
            qq_session_metrics["group_history_tokens_estimated"] += sum(
                message_tokens(item, self.model) for item in shared
            )
        return request.override(messages=[*history, *request.messages])


def qq_history(messages, context, scoped, window: SessionWindow, model: str):
    """Consume prior messages once. Topic history comes from GroupAgent's authorized public view."""
    if isinstance(scoped, GroupRun) and scoped.capability.conversation is not None:
        return QqHistory(scoped.capability.conversation, window, model, scoped.capability)
    key = scoped.session_key if scoped else None
    if key is None:
        # Legacy QQ callers can enter the core without an Atlas/GroupAgent scope.
        ref = context.conversation
        key = SessionKey(
            scope=digest("qq", ref.account_id if ref else None, context.group_id, context.user_id), thread="legacy",
        )
    prior = [
        item for item in messages
        if item.type in {"human", "ai"} and item.additional_kwargs.get("context_source") != "pinned_skill"
    ]
    conversation = key.project(
        pai.ModelRequest(parts=[pai.UserPromptPart(item.text)], metadata={"id": item.id})
        if item.type == "human" else pai.ModelResponse(parts=[pai.TextPart(item.text)], metadata={"id": item.id})
        for item in window.select(
            prior, starts_turn=lambda item: item.type == "human", tokens=lambda item: message_tokens(item, model),
        )
    )
    return QqHistory(conversation, window, model)
