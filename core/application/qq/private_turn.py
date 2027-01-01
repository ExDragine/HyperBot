"""Authenticated tool access for a QQ turn or a restricted scheduled delivery."""

from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Protocol


class FileVerifier(Protocol):
    async def current(self) -> bool: ...


class PendingRecovery(Protocol):
    async def clear_recovery(self) -> None: ...


class DeliveryHooks(Protocol):
    async def delivered(self, sequences: set[str], success: bool) -> None: ...
    async def close(self) -> None: ...


SCHEDULED_SCOPES = frozenset({"skills", "web", "media"})


@dataclass
class TurnAccess:
    user_id: str
    scopes: frozenset[str] | None = None
    file_verifier: FileVerifier | None = None
    low_weekly_quota: bool = field(default=False, init=False)
    delivery_hooks: DeliveryHooks | None = field(default=None, init=False)
    attachment_paths: set[str] = field(default_factory=set, init=False)
    attachment_dir: str | None = field(default=None, init=False)

    def permits(self, scope):
        return self.scopes is None or scope in self.scopes

    @property
    def can_delegate(self) -> bool:
        return self.permits("workspace") and self.permits("team")

    def conversational(self, name, reads, domain):
        return True

    def allow_tool(self, name, reads, domain):
        return self.conversational(name, reads, domain) and self.allow_business(name, domain)

    def allow_business(self, name, domain):
        if self.scopes is None:
            return True
        if name in {"deepseek_web_search", "deepseek_read_url", "deepseek_web_fetch", "web_search", "read_url"}:
            return self.permits("web")
        if name in {"get_paint", "get_video", "get_speech"}:
            return self.permits("media")
        if name in {"webpage_screenshot", "webpage_recording"}:
            return False
        if domain:
            return self.permits("skills")
        return self.permits("platform")


class PrivateRun(TurnAccess):
    """Private scheduled delivery with an explicit set of capabilities."""


@dataclass
class PrivateChatRun(PrivateRun):
    """Foreground private message with its own provider deadline and retry budget."""

    input_text: str | None = None
    on_recovery: Callable[[PendingRecovery], None] | None = None


private_run: ContextVar[PrivateRun | None] = ContextVar("qq_private_run", default=None)
