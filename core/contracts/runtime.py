"""Transport-independent prompt contract. A host opts into evidence only when needed."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Protocol

from pydantic import BaseModel

from .models import AgentArtifact, ConversationRef, Participant, WebCitation
from .ports import ProgressReporter
from .transcript import TurnMessage

JobPrompt = Literal["scheduled-task", "daily-news"]
MediaKind = Literal["image", "audio", "video", "file"]


@dataclass(frozen=True, slots=True)
class AgentRuntimeMedia(AgentArtifact):
    """Request media uses the same fields, with an input kind supported by the provider."""

    kind: MediaKind


@dataclass(frozen=True, slots=True)
class AgentRuntimeRequest:
    session_id: str = ""
    prompt: str = ""
    images: tuple[AgentRuntimeMedia, ...] = ()
    audio: tuple[AgentRuntimeMedia, ...] = ()
    messages: tuple[dict[str, Any], ...] = ()
    user_id: str | None = None
    user_name: str = ""
    group_id: int | None = None
    group_member_role: str | None = None
    capability: str | None = None
    allow_silent_reply: bool = False
    image_inputs: tuple[bytes, ...] = ()
    audio_inputs: tuple[bytes, ...] = ()
    video_inputs: tuple[bytes, ...] = ()
    conversation: ConversationRef | None = None
    principal: Participant | None = None
    capabilities: frozenset[str] = frozenset()
    workspace_key: str | None = None
    tool_overrides: tuple[object, ...] = ()
    pinned_skills: tuple[str, ...] = ()
    include_messages: bool = False
    allow_local_tools: bool = True
    allow_native_web_search: bool = True
    job_prompt: JobPrompt | None = None
    citation_request_text: str | None = None
    output_schema: type[BaseModel] | None = None


@dataclass(frozen=True, slots=True)
class AgentRuntimeResult:
    text: str
    artifacts: tuple[AgentArtifact, ...] = ()
    error: str | None = None
    status: Literal["success", "silent", "timeout", "failed", "cancelled"] = "success"
    run_id: str | None = None
    usage: dict[str, Any] | None = None
    citations: tuple[WebCitation, ...] = ()
    error_code: str | None = None
    structured_output: BaseModel | None = None
    messages: tuple[TurnMessage, ...] = ()
    finish_reason: str | None = None


class PromptRuntime(Protocol):
    """The neutral bridge consumes final text, artifacts and status, never SDK internals."""

    async def prompt(
        self, request: AgentRuntimeRequest, /, *, progress_reporter: ProgressReporter | None = None,
    ) -> AgentRuntimeResult: ...
