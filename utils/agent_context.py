"""Typed immutable context shared by the main agent and injected tools."""

from dataclasses import dataclass
from typing import NotRequired

from typing_extensions import TypedDict

from utils.agent_protocol import ConversationRef, Participant


@dataclass(frozen=True, slots=True)
class FrontierRuntimeContext:
    """Identity and authorization data for one Agent invocation."""

    user_id: str
    group_id: int | None
    group_member_role: str | None
    workspace_dir: str
    conversation: ConversationRef | None = None
    principal: Participant | None = None
    capabilities: frozenset[str] = frozenset()


class FrontierAgentState(TypedDict):
    """Turn fields shared by trusted tools and optional graph state."""

    user_id: str
    group_id: int | None
    image_inputs: list[bytes]
    audio_inputs: list[bytes]
    video_inputs: list[bytes]
    suppress_reply: NotRequired[bool]
