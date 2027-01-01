"""Limit model-facing QQ dialogue history by complete turns."""

import hashlib
import json
import math
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from itertools import pairwise
from typing import TypeVar

from pydantic_ai import Conversation
from pydantic_ai import messages as pai
from pydantic_ai.messages import ModelMessage, TextPart, UserPromptPart

from core.contracts.message_envelope import QQ_TRIGGER_ID_PREFIX as QQ_TRIGGER_ID_PREFIX
from core.contracts.transcript import TurnMessage

from .context_tokens import message_tokens, tool_tokens
from .usage import current_input_margin

T = TypeVar("T")


@dataclass(frozen=True)
class SessionWindow:
    """Fit complete turns, reserving space for an explicitly referenced turn first."""

    max_tokens: int = 4000
    window_fraction: float = 0.1
    input_window: int | None = None

    def __post_init__(self) -> None:
        if self.max_tokens < 0 or not 0 < self.window_fraction <= 1:
            raise ValueError("invalid session window")

    def available(self, *, reserved_tokens: int = 0) -> int:
        if reserved_tokens < 0:
            raise ValueError("negative reservation")
        window = self.input_window
        if not isinstance(window, int) or window <= 0:
            return min(self.max_tokens, 8000)
        return max(0, min(self.max_tokens, int(window * self.window_fraction), window - reserved_tokens))

    def select(
        self,
        messages: Sequence[T],
        *,
        starts_turn: Callable[[T], bool],
        tokens: Callable[[T], int],
        reserved_tokens: int = 0,
        margin: float = 1.0,
        preferred: Callable[[T], bool] | None = None,
    ) -> list[T]:
        if not math.isfinite(margin) or margin < 1:
            raise ValueError("invalid token margin")
        remaining = int(self.available(reserved_tokens=reserved_tokens) / margin)
        starts = [i for i, item in enumerate(messages) if starts_turn(item)]
        order = list(pairwise([*starts, len(messages)]))
        order.reverse()
        priority = next((turn for turn in order if preferred and preferred(messages[turn[0]])), None)
        if priority:
            order.remove(priority)
            order.insert(0, priority)
        selected = []
        for start, end in order:
            costs = [tokens(item) for item in messages[start:end]]
            if any(cost < 0 for cost in costs):
                raise ValueError("negative token count")
            cost = sum(costs)
            if cost > remaining:
                if (start, end) == priority:
                    continue
                break
            selected.append((start, end))
            remaining -= cost
        return [item for start, end in sorted(selected) for item in messages[start:end]]


@dataclass(kw_only=True)
class _PriorPrompt(UserPromptPart):
    source_id: str | None = None


@dataclass(kw_only=True)
class _PriorAnswer(TextPart):
    source_id: str | None = None


def split_history(
    messages: Iterable[ModelMessage], *, keep: frozenset[int] = frozenset(),
) -> tuple[list[_PriorPrompt | _PriorAnswer], list[ModelMessage]]:
    """Separate the host's revocable text from live steps, even in merged model requests.

    A request can merge with its neighbour and lose its metadata. Native part subclasses
    keep their provenance in memory through merges and copies, off the wire.
    """
    history: list[_PriorPrompt | _PriorAnswer] = []
    current: list[ModelMessage] = []
    for message in messages:
        prior = [part for part in message.parts if isinstance(part, (_PriorPrompt, _PriorAnswer)) and id(part) not in keep]
        if not prior:
            current.append(message)
            continue
        history.extend(prior)
        if len(prior) != len(message.parts):
            removed = {id(part) for part in prior}
            current.append(replace(message, parts=[p for p in message.parts if id(p) not in removed]))
    return history, current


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
    return [_compact_turn(message, late) for message in messages]


def _compact_turn(message, late):
    if not isinstance(message, dict) or not (message.get("id") or "").startswith("qq:session:turn:"):
        return message
    try:
        data = json.loads(message["content"])
        trigger = data["trigger"]
        if (
            data.get("turn_status") == "settled"
            and not data.get("own_messages")
            and not trigger.get("attachments")
            and not trigger.get("quote")
            and data["reply_receipt"]["reply_row_id"] not in late
        ):
            text = f"[{trigger['time_ms']} #{trigger['message_id']}] {trigger['content']}"
        else:
            text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        return {**message, "content": text}
    except (KeyError, TypeError, ValueError, AttributeError):
        return message


def _quoted_exchange(item: TurnMessage | _PriorPrompt) -> bool:
    """Only QQ-generated group records can claim priority over newer turns."""
    source_id = item.source_id if isinstance(item, _PriorPrompt) else item.id
    if not (source_id or "").startswith("qq:group:turn:"):
        return False
    text = item.content if isinstance(item, _PriorPrompt) else item.text
    if not isinstance(text, str):
        return False
    try:
        data = json.loads(text)
    except ValueError:
        return False
    return isinstance(data, dict) and data.get("source") == "qq_group_exchange" and data.get("selection") == "quote"


class QqHistory:
    """Map approved QQ records to native history, isolated from this turn's receipts."""

    def __init__(self, conversation: Conversation, window: SessionWindow, model: str):
        self.conversation = conversation
        self.window = window
        self.model = model

    def prepare(self, messages, parts, inputs, tools):
        """Revoke over-budget QQ turns in place in the provider view, including merged prompts."""
        reserved = sum(message_tokens(item, self.model) for item in inputs) + tool_tokens(tools, self.model)
        margin = current_input_margin(self.model)
        history = self.window.select(
            parts, starts_turn=lambda part: isinstance(part, _PriorPrompt),
            tokens=lambda part: message_tokens(part, self.model),
            reserved_tokens=math.ceil(reserved * margin) + 4096, margin=margin, preferred=_quoted_exchange,
        )
        shared = [part for part in history if (part.source_id or "").startswith("qq:group:turn:")]
        if shared:
            from core.application.qq.metrics import qq_session_metrics

            qq_session_metrics["group_model_calls"] += 1
            qq_session_metrics["group_history_tokens_estimated"] += sum(
                message_tokens(item, self.model) for item in shared
            )
        if len(history) != len(parts):
            # Compare part identity within this window. Distinct turns can have identical text.
            _, messages = split_history(messages, keep=frozenset(map(id, history)))
        return messages, [
            {"role": "user" if isinstance(part, _PriorPrompt) else "assistant",
             "content": part.content, "id": part.source_id}
            for part in history
        ]


def qq_history(messages, context, window: SessionWindow, model: str):
    """Only the QQ database supplies history. Never reuse a previous provider conversation."""
    ref = context.conversation
    identity = (ref.account_id if ref else None, context.group_id, context.user_id)
    key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    prior = [
        item for item in messages
        if item.role in {"user", "assistant"} and item.context_source != "pinned_skill"
    ]
    history = []
    for item in window.select(
        prior, starts_turn=lambda item: item.role == "user", tokens=lambda item: message_tokens(item, model),
        preferred=_quoted_exchange,
    ):
        if item.role == "user":
            history.append(pai.ModelRequest(parts=[_PriorPrompt(item.text, source_id=item.id)]))
        else:
            history.append(pai.ModelResponse(parts=[_PriorAnswer(item.text, source_id=item.id)]))
    return QqHistory(Conversation(conversation_id=key, messages=history), window, model)
