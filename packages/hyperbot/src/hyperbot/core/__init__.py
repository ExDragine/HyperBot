"""Shared contracts. Times are Unix seconds unless explicitly named otherwise."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import time
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Protocol

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

Key = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
MAX_TEXT_CHARS = 32768
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_TEXT_CHARS)]
Data = dict[str, Any]


class Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, allow_inf_nan=False)


class Identity(Model):
    realm_id: Key
    actor_id: Key


class AccessContext(Model):
    identity: Identity
    scope_id: Key
    expires_at: float | None = None
    credential: str | None = Field(default=None, exclude=True, repr=False)

    @property
    def scope(self) -> str:
        return digest(self.identity.realm_id, self.scope_id)

    @property
    def owner(self) -> str:
        return digest(self.scope, self.identity.actor_id)


class Receipt(Model):
    key: Key
    confirmed: bool
    reference: str = ""


class Clock(Protocol):
    def __call__(self) -> float: ...


class AuthorizationProvider(Protocol):
    def __call__(self, access: AccessContext, action: str, details: Data) -> bool | Awaitable[bool]: ...


class DeliveryProvider(Protocol):
    async def send(self, body: str, key: str) -> Receipt: ...
    async def lookup(self, key: str) -> Receipt | None: ...


class ModelProvider(Protocol):
    async def generate(self, instruction: str, data: Data, schema: type[Model] | None = None) -> Any: ...


class AgentExecutor(Protocol):
    async def __call__(self, request: Data) -> Any: ...


class ToolProvider(Protocol):
    async def __call__(self, arguments: Data, key: str) -> Data: ...


class EvidenceProvider(Protocol):
    async def __call__(self, rule: Data) -> Data: ...


class SkillCatalog(Protocol):
    async def current(self, scope: str, name: str) -> str | None: ...
    async def apply(self, scope: str, operation: str, change: Data) -> Receipt: ...
    async def lookup(self, scope: str, operation: str) -> Receipt | None: ...


class EventJournal(Protocol):
    @property
    def seq(self) -> int: ...

    async def read_events(self, start: int, end: int) -> list[Data]: ...


class HyperBotError(Exception):
    pass


class Denied(HyperBotError):
    pass


class Conflict(HyperBotError):
    pass


class Stale(Conflict):
    pass


class Unconfirmed(HyperBotError):
    pass


def canonical(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(*parts: Any) -> str:
    return hashlib.sha256(canonical(parts).encode()).hexdigest()


async def invoke(fn: Callable | None, *args: Any) -> Any:
    if fn is None:
        raise Denied("missing provider")
    if inspect.iscoroutinefunction(fn):
        return await fn(*args)
    result = await asyncio.to_thread(fn, *args)
    return await result if inspect.isawaitable(result) else result


def check_payload(a: AccessContext, data: Any) -> None:
    """Never persist or forward a copy of the active credential."""
    if a.credential:
        secret = a.credential.removeprefix("Bearer ")
        if secret and secret in canonical(data):
            raise Denied("credential in payload")


class Component:
    def __init__(
        self, *, storage=None, authorize: AuthorizationProvider | None = None, clock: Clock = time.time
    ):
        from ..storage import SQLiteStore

        self.owned = storage is None
        self.storage = storage if storage is not None else SQLiteStore()
        self.authorize = authorize
        self.clock = clock
        self._loops: set[asyncio.Task] = set()

    async def guard(self, a: AccessContext, action: str, **details: Any) -> None:
        def valid():
            return a.expires_at is None or self.clock() < a.expires_at

        if not valid() or await invoke(self.authorize, a, action, details) is not True or not valid():
            raise Denied(action)

    def poll(self, fn: Callable, interval: float = 15) -> asyncio.Task:
        if interval <= 0:
            raise ValueError("interval")

        async def run():
            from pydantic_ai_harness.timers import TimerRegistry

            wake = asyncio.Event()
            registry = TimerRegistry(on_wakeup=lambda _: wake.set())
            # Only the in-process wakeup is transient. Read due work from the
            # host store on each pass, with no overlapping or catch-up calls.
            while True:
                await fn()
                async with registry.opened():
                    timer = registry.schedule(prompt="poll", delay_seconds=interval)
                    await wake.wait()
                    registry.cancel(timer.id)
                    wake.clear()

        task = asyncio.create_task(run())
        self._loops.add(task)
        return task

    async def stop_polling(self):
        pending = tuple(self._loops)
        for t in pending:
            t.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        self._loops.difference_update(pending)

    async def close(self):
        await self.stop_polling()
        if self.owned:
            await self.storage.close()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.close()
