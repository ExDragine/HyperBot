"""Public group state. Actor, room and message IDs come from the adapter."""

from typing import Literal

from pydantic import Field, field_validator

from ..core import Key, Model

Mode = Literal["mention_only", "auto", "always_awake", "every_message_task"]
Action = Literal["silent", "offer", "answer", "task", "supplement"]
MemoryKind = Literal["knowledge", "convention", "decision", "member"]
Scope = Literal["web", "skills", "workspace", "platform", "media", "team", "code", "mcp", "memory"]


_V1_DEFAULTS: list[Scope] = ["web", "skills", "workspace", "platform", "media", "team", "code"]


def _defaults() -> list[Scope]:
    return [*_V1_DEFAULTS, "memory"]


class GroupProfile(Model):
    scopes_version: Literal[2] = 2
    mode: Mode = "auto"
    persona: str = Field(default="", max_length=500)
    rules: str = Field(default="", max_length=1000)
    scopes: list[Scope] = Field(
        default_factory=_defaults,
        max_length=9,
    )
    request_limit: int = Field(default=64, ge=1, le=128)
    tool_limit: int = Field(default=64, ge=0, le=256)
    quiet_after: int = Field(default=100, ge=1, le=10000)
    topic_seconds: int = Field(default=1800, ge=60, le=86400)


class GroupMessage(Model):
    id: Key
    text: str = Field(max_length=32768)
    reply_to: Key | None = None
    addressed: bool = False
    proactive: bool = True
    task: bool = False


class GroupDecision(Model):
    action: Action
    topic_id: Key
    reason: str
    matched: bool = False


class GroupMemory(Model):
    kind: MemoryKind
    key: Key = Field(max_length=64)
    value: str = Field(min_length=1, max_length=512)
    author: Key
    source: Key
    updated: float


class Contribution(Model):
    id: Key
    actor: Key
    text: str
    replies: list[str] = Field(default_factory=list)
    answer: str = ""


class Topic(Model):
    id: Key
    owner: Key
    updated: float
    state: Literal["open", "muted", "closed"] = "open"
    entries: list[Contribution] = Field(default_factory=list)
    task_id: Key | None = None
    task_owner: Key | None = None
    status: str = ""
    offered: bool = False
    background: bool = False

    @property
    def active(self) -> bool:
        return self.status in {"queued", "running", "waiting", "paused", "blocked"}

    def contains(self, message: str) -> bool:
        return any(item.id == message or message in item.replies for item in self.entries)


class GroupState(Model):
    profile: GroupProfile = Field(default_factory=GroupProfile)
    memory: list[GroupMemory] = Field(default_factory=list)
    topics: list[Topic] = Field(default_factory=list)
    unattended: int = 0
    ignored: int = 0

    @field_validator("profile", mode="before")
    @classmethod
    def upgrade_legacy_defaults(cls, value):
        # The old UI also saved the default list on unrelated persona/mode edits.
        # Never expand a custom allowlist or re-enable memory after an explicit opt-out.
        if isinstance(value, dict) and "scopes_version" not in value and value.get("scopes") == _V1_DEFAULTS:
            return {**value, "scopes": _defaults()}
        return value

    def topic(self, topic_id: str) -> Topic:
        for t in self.topics:
            if t.id == topic_id:
                return t
        raise KeyError(topic_id)
