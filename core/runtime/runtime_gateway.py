"""Protocol-neutral entry point for running the HyperBot QQ Pydantic AI Harness."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import TYPE_CHECKING

from core.contracts import ConversationRef, ProgressReporter, WebCitation, normalize_workspace_key
from core.contracts.runtime import AgentRuntimeRequest, AgentRuntimeResult
from core.media import resolve_media, standard_media_block

from .artifacts import result_artifacts
from .citations import cited_message, wants_web_citations

if TYPE_CHECKING:
    from .execution import AgentResult


_VISIBLE_TEXT_BLOCK_TYPES = frozenset({"text", "output_text"})
_REASONING_BLOCK_TYPES = frozenset({"analysis", "reasoning", "reasoning_text", "thinking"})
_MISSING = object()


def _content_text(content: object) -> str:
    """Extract visible text without traversing reasoning content blocks.

    DeepSeek Responses returns chain-of-thought as a nested
    ``reasoning -> reasoning_text`` output item.  Walking every ``content``
    field recursively would turn that private item into the QQ reply.
    """

    if isinstance(content, str):
        return content
    if isinstance(content, Mapping):
        block_type = str(content.get("type", "")).casefold()
        if block_type in _REASONING_BLOCK_TYPES:
            return ""
        if block_type in _VISIBLE_TEXT_BLOCK_TYPES or "text" in content:
            return str(content.get("text", ""))
        nested = content.get("content", _MISSING)
        if nested is not _MISSING:
            return _content_text(nested)
        return ""
    if isinstance(content, list):
        return "\n".join(part for item in content if (part := _content_text(item)))
    return str(content or "")


def _message_text(value: object) -> str:
    """Return only model-visible text from a turn or provider message."""

    text = getattr(value, "text", _MISSING)
    if text is not _MISSING and text is not None:
        if isinstance(text, str):
            return text
        if callable(text):
            try:
                text = text()
            except (TypeError, AttributeError):
                text = _MISSING
            else:
                if text:
                    return str(text)
                text = _MISSING
        else:
            return str(text)

    content = getattr(value, "content", _MISSING)
    if content is _MISSING or content is None:
        content = value
    return _content_text(content)


async def _message_output(message: object, user_text: str) -> tuple[str, tuple[WebCitation, ...]]:
    text, sources = cited_message(message, numbered=False)
    if not sources:
        return _message_text(message).strip(), ()
    if await wants_web_citations(user_text):
        text, sources = cited_message(message)
        return text.strip(), sources
    return text.strip(), ()


def _qq_group_id(conversation: ConversationRef | None) -> int | None:
    """Translate a QQ group identity for the turn context."""

    if conversation is None or conversation.platform != "qq" or conversation.kind != "group":
        return None
    try:
        return int(conversation.conversation_id)
    except (TypeError, ValueError):
        return None


def _conversation_workspace_key(conversation: ConversationRef | None) -> str | None:
    """Derive an isolated key when a new adapter omits an explicit key."""

    if conversation is None:
        return None
    identity = json.dumps(
        [
            conversation.platform,
            conversation.account_id,
            conversation.tenant_id,
            conversation.kind,
            conversation.parent_id,
            conversation.conversation_id,
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return normalize_workspace_key(f"conversation:{identity}")


def _request_identity(request: AgentRuntimeRequest) -> tuple[str, str, int | None, str | None]:
    """Build the old cognitive identity without leaking it into new adapters."""

    principal = request.principal
    user_id = request.user_id or (principal.id if principal is not None else None)
    if user_id is None:
        user_id = f"agent-{request.session_id or request.workspace_key or 'request'}"
    user_name = request.user_name or (principal.display_name if principal is not None else "Agent client")
    group_id = request.group_id if request.group_id is not None else _qq_group_id(request.conversation)
    group_member_role = request.group_member_role or (principal.role if principal is not None else None)
    return str(user_id), user_name, group_id, group_member_role


class HyperBotRuntime:
    """Adapt ``ChatEngine`` to a transport-independent request contract."""

    def __init__(self, cognitive=None) -> None:
        self._cognitive = cognitive

    def _get_cognitive(self):
        if self._cognitive is None:
            from core.runtime.cognitive import ChatEngine

            self._cognitive = ChatEngine()
        return self._cognitive

    async def _execute(
        self,
        request: AgentRuntimeRequest,
        *,
        progress_reporter: ProgressReporter | None = None,
    ) -> AgentResult:
        content: list[dict] = [{"type": "text", "text": request.prompt}]
        content.extend(
            (
                standard_media_block(
                    resolve_media(
                        item.data,
                        item.kind,
                        declared_mime=item.mime_type,
                    )
                )
            )
            for item in (*request.images, *request.audio)
        )
        user_id, user_name, group_id, group_member_role = _request_identity(request)
        workspace_key = (
            normalize_workspace_key(request.workspace_key)
            if request.workspace_key
            else _conversation_workspace_key(request.conversation)
        )
        return await self._get_cognitive().chat_agent(
            list(request.messages) or [{"role": "user", "content": content}],
            user_id=user_id,
            user_name=user_name,
            capability=request.capability,
            group_id=group_id,
            group_member_role=group_member_role,
            image_inputs=list(request.image_inputs or tuple(item.data for item in request.images)),
            audio_inputs=list(request.audio_inputs or tuple(item.data for item in request.audio)),
            video_inputs=list(request.video_inputs),
            progress_reporter=progress_reporter,
            user_text=request.prompt,
            allow_silent_reply=request.allow_silent_reply,
            job_prompt=request.job_prompt,
            conversation=request.conversation,
            principal=request.principal,
            capabilities=request.capabilities,
            tool_overrides=request.tool_overrides,
            pinned_skills=request.pinned_skills,
            include_messages=request.include_messages,
            allow_local_tools=request.allow_local_tools,
            allow_native_web_search=request.allow_native_web_search,
            output_schema=request.output_schema,
            workspace_key_override=workspace_key,
        )

    async def prompt(
        self,
        request: AgentRuntimeRequest,
        *,
        progress_reporter: ProgressReporter | None = None,
    ) -> AgentRuntimeResult:
        if request.job_prompt == "daily-news" and request.allow_native_web_search:
            from core.providers.deepseek.news import require_supported

            require_supported()
        result = await self._execute(request, progress_reporter=progress_reporter)
        user_text = request.prompt if request.citation_request_text is None else request.citation_request_text
        return await normalize_result(result, user_text, request=request)


async def normalize_result(result: AgentResult, user_text: str, *, request: AgentRuntimeRequest | None = None) -> AgentRuntimeResult:
    if not isinstance(result, dict) or not isinstance(result.get("response"), dict):
        return AgentRuntimeResult("", status="failed", error_code="invalid_agent_result")
    response = result["response"]
    response_messages = response.get("messages") or []
    final_message = response_messages[-1] if response_messages else ""
    status = result.get("status", "failed" if result.get("error") else "success")
    if result.get("should_reply") is False and status == "success":
        status = "silent"
    # Jobs must not invoke a second decision model to choose the display of citations.
    if request and request.job_prompt:
        text, citations = _message_text(final_message).strip(), ()
    else:
        text, citations = await _message_output(final_message, user_text)
    final = next((m for m in reversed(response_messages) if getattr(m, "role", None) == "assistant"), None)
    return AgentRuntimeResult(
        text=text,
        artifacts=result_artifacts(result),
        error=str(result["error"]) if result.get("error") else None,
        status=status,
        run_id=result.get("run_id"),
        usage=result.get("usage"),
        citations=citations,
        error_code=result.get("error_code"),
        structured_output=response.get("structured_response") if request and request.output_schema else None,
        messages=tuple(response_messages) if request and request.include_messages else (),
        finish_reason=getattr(final, "finish_reason", None),
    )
