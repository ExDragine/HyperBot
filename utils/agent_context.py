"""Typed immutable context shared by the main agent and injected tools."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import NotRequired

from typing_extensions import TypedDict

from utils.agent_protocol import ConversationRef, Participant
from utils.qq_services import QqServices


@dataclass(frozen=True, slots=True)
class AgentContext:
    """Identity and authorization data for one Agent invocation."""

    user_id: str = ""
    group_id: int | None = None
    group_member_role: str | None = None
    workspace_dir: str = ""
    conversation: ConversationRef | None = None
    principal: Participant | None = None
    capabilities: frozenset[str] = frozenset()
    virtual_roots: Mapping[str, str] = field(default_factory=dict, hash=False)
    blocked_virtual_paths: tuple[str, ...] = ()
    # Host-owned service handle, never part of a prompt, tool schema or identity.
    qq_services: QqServices | None = field(default=None, repr=False, compare=False)

    def __post_init__(self):
        roots = dict(self.virtual_roots)
        if self.workspace_dir:
            roots.setdefault("/", self.workspace_dir)
        object.__setattr__(self, "virtual_roots", MappingProxyType(roots))
        object.__setattr__(self, "blocked_virtual_paths", tuple(self.blocked_virtual_paths))

    @property
    def bot_user_id(self) -> str | None:
        if self.conversation and self.conversation.platform == "qq":
            return self.conversation.account_id
        return None


EMPTY_CONTEXT = AgentContext()


class AgentState(TypedDict):
    """Turn fields injected into trusted tools."""

    image_inputs: list[bytes]
    audio_inputs: list[bytes]
    video_inputs: list[bytes]
    suppress_reply: NotRequired[bool]
