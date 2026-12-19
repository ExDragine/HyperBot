"""Scoped continuations for native Pydantic AI agents and delivery-managed hosts."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from itertools import pairwise
from math import isfinite
from typing import Any, TypeVar

from pydantic_ai import Agent, AgentRunResult, Conversation, ConversationTypeAdapter, UsageLimits
from pydantic_ai.conversation_store import ConversationStore
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, TextPart, UserPromptPart
from pydantic_ai.usage import RunUsage
from pydantic_ai_harness.conversation_search import ConversationSearch, ConversationStoreHistorySource

from .core import AccessContext, Component, Denied, Key, Model, check_payload, digest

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
        if not isfinite(margin) or margin < 1:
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
    messages: Iterable[ModelMessage],
) -> tuple[list[_PriorPrompt | _PriorAnswer], list[ModelMessage]]:
    """Separate the host's revocable text from live steps, even in merged model requests.

    A request can merge with its neighbour and lose its metadata. Native part subclasses
    keep their provenance in memory through merges and copies, off the wire.
    """
    history: list[_PriorPrompt | _PriorAnswer] = []
    current: list[ModelMessage] = []
    for message in messages:
        prior = [part for part in message.parts if isinstance(part, (_PriorPrompt, _PriorAnswer))]
        if not prior:
            current.append(message)
            continue
        history.extend(prior)
        if len(prior) != len(message.parts):
            if isinstance(message, ModelRequest):
                current.append(
                    replace(message, parts=[p for p in message.parts if not isinstance(p, _PriorPrompt)])
                )
            else:
                current.append(
                    replace(message, parts=[p for p in message.parts if not isinstance(p, _PriorAnswer)])
                )
    return history, current


class SessionKey(Model):
    """Actor-owned transcript, or a public topic projected by its host."""

    scope: Key
    thread: Key

    @property
    def id(self) -> str:
        return digest("hyperbot.session", self.scope, self.thread)

    @classmethod
    def personal(cls, access: AccessContext, thread: str = "default") -> SessionKey:
        return cls(scope=access.owner, thread=thread)

    @classmethod
    def topic(cls, access: AccessContext, topic_id: str) -> SessionKey:
        return cls(scope=access.scope, thread=topic_id)

    def project(self, messages: Iterable[ModelMessage] = ()) -> Conversation:
        """Import approved dialogue text only. Drop stale instructions and provider state."""
        history: list[ModelMessage] = []
        for message in messages:
            source_id = (message.metadata or {}).get("id")
            for part in message.parts:
                if isinstance(part, UserPromptPart) and isinstance(part.content, str):
                    prompt = _PriorPrompt(part.content, source_id=source_id, timestamp=part.timestamp)
                    history.append(ModelRequest(parts=[prompt]))
                elif isinstance(part, TextPart):
                    history.append(ModelResponse(parts=[_PriorAnswer(part.content, source_id=source_id)]))
                else:
                    raise ValueError("host history must contain only approved dialogue text")
        return Conversation(conversation_id=self.id, messages=history)


def _turn_limits(limits: UsageLimits, prior: RunUsage) -> UsageLimits:
    """UsageLimits counts from the carried usage. Leave per-request ceilings untouched."""
    return replace(
        limits,
        **{
            name: value + spent
            for name, spent in (
                ("request_limit", prior.requests),
                ("tool_calls_limit", prior.tool_calls),
                ("input_tokens_limit", prior.input_tokens),
                ("output_tokens_limit", prior.output_tokens),
                ("total_tokens_limit", prior.total_tokens),
                ("cost_limit", prior.cost or 0),
            )
            if (value := getattr(limits, name)) is not None
        },
    )


@dataclass(frozen=True)
class ChatSession:
    """A private native ConversationStore binding. Recheck access at each storage boundary."""

    component: Component
    access: AccessContext
    thread: str = "default"

    @property
    def key(self) -> SessionKey:
        return SessionKey.personal(self.access, self.thread)

    async def _store(self, action: str) -> ConversationStore:
        check_payload(self.access, self.key.thread)
        await self.component.guard(self.access, "session." + action, thread=self.key.thread)
        return self.component.storage.conversations

    async def load(self) -> Conversation:
        store = await self._store("read")
        return await store.load(self.key.id, scope=self.key.scope) or self.key.project()

    def search_capability(self) -> ConversationSearch:
        """Give a model native ranked recall, limited to this conversation."""
        return ConversationSearch(source=_SessionSource(self), scope="conversation")

    async def save(self, value: Conversation | AgentRunResult[Any]) -> None:
        """Commit once. Native revision conflicts propagate without retrying the agent."""
        conversation = value if isinstance(value, Conversation) else value.conversation
        if conversation.conversation_id != self.key.id:
            raise Denied("wrong conversation")
        if self.access.credential:
            check_payload(self.access, ConversationTypeAdapter.dump_python(conversation, mode="json"))
        store = await self._store("write")
        await store.save(value, scope=self.key.scope)

    async def run(
        self,
        agent: Agent,
        prompt: Any = None,
        *,
        commit: bool = True,
        usage_limits: UsageLimits | None = None,
        **kwargs: Any,
    ) -> AgentRunResult[Any]:
        """Run a turn. Use commit=False and save(result) for host-confirmed delivery."""
        conversation = await self.load()
        if self.access.credential and prompt is not None:
            message = ModelRequest(parts=[UserPromptPart(prompt)])
            check_payload(
                self.access,
                ConversationTypeAdapter.dump_python(Conversation(messages=[message]), mode="json"),
            )
        result = await agent.run(
            prompt,
            conversation=conversation,
            usage_limits=_turn_limits(usage_limits or UsageLimits(), conversation.usage),
            **kwargs,
        )
        if commit:
            await self.save(result)
        return result

    async def fork(self, thread: str, *, at: int | None = None) -> ChatSession:
        destination = replace(self, thread=thread)
        store = await self._store("read")
        await destination._store("write")
        await store.fork(self.key.id, new_conversation_id=destination.key.id, at=at, scope=self.key.scope)
        return destination

    async def delete(self) -> None:
        store = await self._store("delete")
        await store.delete(self.key.id, scope=self.key.scope)


@dataclass(frozen=True)
class _SessionSource:
    session: ChatSession

    async def search(
        self,
        query: str,
        *,
        conversation_id: str | None,
        run_id: str | None,
        limit: int,
        context_lines: int,
    ):
        key = self.session.key
        if conversation_id != key.id:
            raise Denied("wrong conversation")
        store = await self.session._store("read")
        source = ConversationStoreHistorySource(store, conversation_scope=key.scope)
        return await source.search(
            query,
            conversation_id=key.id,
            run_id=run_id,
            limit=limit,
            context_lines=context_lines,
        )
