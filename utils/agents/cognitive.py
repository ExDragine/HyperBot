"""Shared HyperBot QQ turn preparation, Harness execution and result extraction."""

import hashlib
import logging
import os
import time
import uuid
from collections.abc import Iterable, Mapping
from typing import Any, Literal, cast

from hyperbot import SessionWindow

import tools as _tool_registry
from utils.agent_context import AgentContext, AgentState
from utils.agent_protocol import AgentArtifact, ConversationRef, Participant
from utils.configs import EnvConfig
from utils.ens_gate import _ens_prefix
from utils.llm_factory import (
    catalog_model_profile,
    chat_reasoning_kwargs,
    create_agent_model,
    native_web_search_middleware,
    native_web_search_support,
    provider_hosted_tools_middleware,
    provider_request_overrides,
    provider_supports_tool_search,
    provider_uses_responses_api,
)
from utils.media import MediaKind, detect_mime_type, inline_media_bytes, media_block_kind
from utils.providers import standalone_web_search_hint
from utils.task_list_reply import result_messages
from utils.tool_registry import ToolContext, tool

from .capture import detect_browser_capture_intent
from .execution import current_run_id, managed_agent_turn
from .inputs import filter_messages_for_model_capabilities
from .media_inputs import MediaInputs
from .progress import (
    ProgressEvent,
    ProgressReporter,
    emit_progress,
)
from .prompts import JobPrompt, PromptProfile
from .prompts import load_system_prompt as compose_system_prompt
from .runtime import agent_thread_id, conversation_workspace_key, normalize_workspace_key
from .session_context import QQ_TRIGGER_ID_PREFIX, compact_history
from .subagents import build_document_spec
from .tool_errors import WEB_SEARCH_TOOL_NAMES
from .transcript import reply
from .workspace import prepare_workspace

logger = logging.getLogger(__name__)


_ARTIFACT_KINDS = frozenset({"image", "audio", "video", "file"})
_QQ_COMMON_DEFAULT_MODULES = frozenset(
    {"milky_file", "milky_friend", "milky_system", "paint", "video", "speech", "reminder", "scheduled_task"}
)
_QQ_COMMON_DEFAULT_NAMES = frozenset({"get_paint", "get_video", "get_speech"})

def _normalized_artifact_kind(value: object) -> MediaKind | None:
    kind = str(value or "").lower()
    if kind == "voice":
        kind = "audio"
    return cast(MediaKind, kind) if kind in _ARTIFACT_KINDS else None


def _mapping_source(block: Mapping[str, object]) -> tuple[str | None, str | None]:
    """Read a neutral URL/path source from standard or legacy content blocks."""

    block_type = str(block.get("type") or "")
    value: object = block.get("url")
    if value is None and block_type in {"image_url", "audio_url", "video_url", "input_image"}:
        value = block.get(block_type)
    if isinstance(value, Mapping):
        value = value.get("url")
    url = str(value) if isinstance(value, str) and value else None
    path_value = block.get("path")
    path = str(path_value) if isinstance(path_value, str) and path_value else None
    if url and url.startswith("data:"):
        url = None
    return url, path


def _artifact_from_mapping(block: Mapping[str, object]) -> AgentArtifact | None:
    kind = media_block_kind(block) or _normalized_artifact_kind(block.get("kind"))
    if kind is None:
        return None
    decoded = inline_media_bytes(block)
    raw = bytes(decoded[0]) if decoded and decoded[0] else None
    if raw is None:
        raw_value = block.get("raw", block.get("data"))
        if isinstance(raw_value, (bytes, bytearray)) and raw_value:
            raw = bytes(raw_value)
    decoded_mime = decoded[1] if decoded else None
    url, path = _mapping_source(block)
    name_value = block.get("name") or block.get("filename")
    name = str(name_value) if isinstance(name_value, str) and name_value else None
    declared_mime = block.get("mime_type") or block.get("mimetype") or decoded_mime
    if raw is None and not url and not path:
        return None
    mime_type = detect_mime_type(
        raw or b"",
        kind=kind,
        declared_mime=str(declared_mime) if declared_mime else None,
        file_name=name,
    )
    return AgentArtifact(
        kind=kind,
        data=raw or b"",
        mime_type=mime_type,
        name=name,
        url=url,
        path=path,
    )


def _native_media_artifact(block: object) -> AgentArtifact | None:
    """Convert a model-native media block into a platform-neutral artifact."""

    if not isinstance(block, Mapping):
        return None
    return _artifact_from_mapping(block)


def _ai_media_artifacts(message, *, final: bool):
    blocks = getattr(message, "content_blocks", None)
    if blocks is None:
        blocks = getattr(message, "content", None)
    if not isinstance(blocks, (list, tuple)):
        return
    for block in blocks:
        # Intermediate model calls may finish a hosted image before requesting a local tool.
        if not final and not (isinstance(block, Mapping) and block.get("type") == "image" and block.get("base64")):
            continue
        if artifact := _native_media_artifact(block):
            yield artifact


def _segment_value(segment: object, *names: str) -> object:
    if isinstance(segment, Mapping):
        for name in names:
            if name in segment:
                return segment[name]
        return None
    for name in names:
        value = getattr(segment, name, None)
        if value is not None:
            return value
    return None


def _artifact_from_segment(segment: object) -> AgentArtifact | None:
    """Convert a tool artifact segment without importing a platform SDK."""

    if isinstance(segment, AgentArtifact):
        return segment
    if isinstance(segment, Mapping):
        return _artifact_from_mapping(segment)

    kind = _normalized_artifact_kind(_segment_value(segment, "kind", "type"))
    if kind is None:
        return None
    raw_value = _segment_value(segment, "raw", "data")
    raw = bytes(raw_value) if isinstance(raw_value, (bytes, bytearray)) and raw_value else None
    url_value = _segment_value(segment, "url")
    path_value = _segment_value(segment, "path")
    url = str(url_value) if isinstance(url_value, str) and url_value else None
    path = os.fsdecode(path_value) if isinstance(path_value, (str, os.PathLike)) and path_value else None
    if url and url.startswith("data:"):
        decoded = inline_media_bytes({"type": kind, "url": url})
        if decoded and decoded[0]:
            raw = bytes(decoded[0])
            url = None
            declared_mime = decoded[1]
        else:
            declared_mime = None
    else:
        declared_mime = _segment_value(segment, "mime_type", "mimetype")
    name_value = _segment_value(segment, "name", "filename")
    name = str(name_value) if isinstance(name_value, str) and name_value else None
    if raw is None and not url and not path:
        return None
    mime_type = detect_mime_type(
        raw or b"",
        kind=kind,
        declared_mime=str(declared_mime) if declared_mime else None,
        file_name=name,
    )
    return AgentArtifact(
        kind=kind,
        data=raw or b"",
        mime_type=mime_type,
        name=name,
        url=url,
        path=path,
    )


def _iter_tool_artifact_segments(value: object):
    """Yield media-like values from a legacy segment-shaped artifact.

    This intentionally relies only on the small segment protocol (``type``,
    ``raw``, ``url`` and friends), so a tool's historical segment container
    can cross the boundary without making Agent Core import or return a
    platform type.
    """

    if isinstance(value, AgentArtifact) or isinstance(value, Mapping):
        yield value
        return
    if isinstance(value, (str, bytes, bytearray)):
        return
    if isinstance(value, Iterable):
        for item in value:
            yield from _iter_tool_artifact_segments(item)
        return
    yield value


_DEFAULT_TOOL_RUNTIME = cast(ToolContext[AgentContext, AgentState], None)


@tool
def skip_reply(
    reason: Literal[
        "not_addressed",
        "conversation_complete",
        "duplicate_or_stale",
        "would_interrupt",
    ],
    runtime: ToolContext[AgentContext, AgentState] = _DEFAULT_TOOL_RUNTIME,
) -> Any:
    """在无需打扰群聊时结束本轮且不发送任何回复。

    仅当消息没有明确询问或点名你、话题已经自然结束、内容重复/过时，或回复会打断
    他人对话时使用。应在调用任何发送或写入工具之前选择；不要用它拒绝正常请求。
    私聊和明确点名场景不会提供此工具。
    """
    from .pydantic_tools import EndTurn

    runtime.state["suppress_reply"] = True
    raise EndTurn


_PROVIDER_NAMESPACE = "hyperbot-qq-v1"


def _named_item_key(item: Any) -> tuple[str, str]:
    """Return a deterministic sort key for tools and subagent specs."""
    name = item.get("name", "") if isinstance(item, dict) else getattr(item, "name", "")
    normalized = str(name)
    return normalized.casefold(), normalized


def _stable_named_items(items) -> list:
    """Keep provider-visible tool/subagent arrays stable across requests."""
    return sorted(items, key=_named_item_key)


def _merge_named_items(*groups) -> list:
    """Merge tool-like values by public name while preserving stable order."""

    merged = []
    seen: set[tuple[str, str]] = set()
    for group in groups:
        for item in group:
            key = _named_item_key(item)
            if key in seen:
                continue
            seen.add(key)
            merged.append(item)
    return _stable_named_items(merged)


def _prompt_cache_key(*, model: str, workspace_key: str) -> str:
    """Build a short pseudonymous OpenAI cache-routing key for one workspace."""
    material = "\0".join((_PROVIDER_NAMESPACE, "openai-prompt-cache", model, workspace_key))
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()[:40]
    return f"{_PROVIDER_NAMESPACE}:{digest}"


def _provider_user_id(*, workspace_key: str) -> str:
    """Build a provider-safe pseudonym for a workspace."""
    material = "\0".join((_PROVIDER_NAMESPACE, "provider-user", workspace_key))
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()[:40]
    return f"{_PROVIDER_NAMESPACE}_user_{digest}"


def _provider_request_overrides(
    *,
    model: str,
    provider: str | None,
    workspace_key: str,
) -> dict[str, Any]:
    """Return request fields supported by the route's first-party API only."""
    return provider_request_overrides(
        model,
        provider,
        user_id=_provider_user_id(workspace_key=workspace_key),
        cache_key=_prompt_cache_key(model=model, workspace_key=workspace_key),
    )


class _LazyToolRegistry:
    def __getattr__(self, name):
        return getattr(_tool_registry.agent_tools, name)


agent_tools = _LazyToolRegistry()


class ChatEngine:
    def __init__(self):
        self._component_revision = None

    def __getattr__(self, name):
        if name in {"tools", "document_subagent"} and "_component_revision" in self.__dict__:
            self._build_components()
            return self.__dict__[name]
        raise AttributeError(name)

    def _build_components(self):
        self.tools = _stable_named_items(agent_tools.direct_tools)
        self.document_subagent = build_document_spec()
        self._component_revision = EnvConfig.REVISION

    def _tools_for_capabilities(self, capabilities: frozenset[str]) -> list:
        """Select a tool snapshot for an explicit platform capability set.

        Empty capabilities select the default tools for scheduled tasks and direct callers.
        Injected registries may expose only ``direct_tools``.
        """

        default_tools = getattr(self, "tools", [])
        if not capabilities:
            return default_tools
        direct_for = getattr(agent_tools, "direct_tools_for", None)
        if callable(direct_for):
            return _stable_named_items(direct_for(capabilities))
        return default_tools

    async def _prepare_components(self, *, with_document: bool = True):
        if "_component_revision" not in self.__dict__:
            return
        # A tools-only group turn must leave the full model revision pending.
        if with_document and self._component_revision != EnvConfig.REVISION:
            self._build_components()
        else:
            self.tools = _stable_named_items(agent_tools.direct_tools)

    @staticmethod
    def load_system_prompt(
        group_id: int | None = None,
        *,
        profile: PromptProfile = "qq",
    ) -> str:
        system_prompt = compose_system_prompt(group_id, profile=profile)
        if profile != "daily-news":
            system_prompt += (
                "\n优先用 load_capability(id=技能名) 加载对应技能，下一步再调用其工具。"
                "查文件内容优先用 search_files。长文件用 read_file(path=虚拟路径, limit=120) 定位，再按需分页。"
            )
        return system_prompt

    @staticmethod
    async def extract_artifacts(response) -> list[AgentArtifact]:
        """Extract neutral tool artifacts and native media blocks.

        Convert local tool receipts to AgentArtifact without constructing
        platform message objects in Agent Core.
        """
        if not response or not isinstance(response, dict):
            logger.warning("⚠️ extract_artifacts: response 为空或不是字典类型")
            return []

        artifacts: list[AgentArtifact] = []
        response_messages = response.get("messages", [])
        final_ai = next((msg for msg in reversed(response_messages) if getattr(msg, "type", None) == "ai"), None)
        last_human = next((
            i for i in reversed(range(len(response_messages)))
            if getattr(response_messages[i], "type", None) == "human"
            and not getattr(response_messages[i], "additional_kwargs", {}).get("context_source")
        ), -1)
        for index, message in enumerate(response_messages):
            if index > last_human and getattr(message, "type", None) == "ai":
                artifacts.extend(_ai_media_artifacts(message, final=message is final_ai))
            if getattr(message, "type", None) != "tool":
                continue
            raw_artifact = getattr(message, "artifact", None)
            if raw_artifact is None:
                continue
            tool_name = getattr(message, "name", "unknown")
            extracted = [
                artifact
                for segment in _iter_tool_artifact_segments(raw_artifact)
                if (artifact := _artifact_from_segment(segment)) is not None
            ]
            if extracted:
                artifacts.extend(extracted)
                logger.info("📤 提取中性媒体工件: %s - 数量: %s", tool_name, len(extracted))

        logger.info("📨 总共提取到 %s 个中性媒体工件", len(artifacts))
        return artifacts

    @managed_agent_turn
    async def chat_agent(  # noqa: C901
        self,
        messages,
        user_id,
        user_name,
        capability: str | None = None,
        group_id: int | None = None,
        image_inputs: list[bytes] | None = None,
        audio_inputs: list[bytes] | None = None,
        video_inputs: list[bytes] | None = None,
        thread_id_override: uuid.UUID | str | None = None,
        group_member_role: str | None = None,
        progress_reporter: ProgressReporter | None = None,
        user_text: str | None = None,
        allow_silent_reply: bool = False,
        conversation: ConversationRef | None = None,
        principal: Participant | None = None,
        capabilities: frozenset[str] = frozenset(),
        workspace_key_override: str | None = None,
        tool_overrides: tuple[object, ...] = (),
        pinned_skills: tuple[str, ...] = (),
        include_messages: bool = False,
        allow_local_tools: bool = True,
        allow_native_web_search: bool = True,
        job_prompt: JobPrompt | None = None,
    ):
        from .group_turn import group_run
        group = group_run.get() if group_id is not None and job_prompt is None else None
        if group:
            if (group.group_id, group.user_id) != (group_id, str(user_id)):
                raise ValueError("group turn identity mismatch")
            allow_native_web_search = allow_native_web_search and group.permits("web")
        capture = allow_local_tools and (not group or group.allow_business("webpage_screenshot", False))
        allowed_capture_tools = await detect_browser_capture_intent(user_text) if capture else set()
        group_qa = group is not None and group.harness is None
        if allow_local_tools:
            await self._prepare_components(with_document=not group_qa)
        selected_tools = self._tools_for_capabilities(capabilities) if allow_local_tools else []
        if allow_local_tools and tool_overrides:
            selected_tools = _merge_named_items(selected_tools, tool_overrides)
        workspace_key = normalize_workspace_key(
            workspace_key_override or conversation_workspace_key(user_id, group_id)
        )
        uses_responses_api = provider_uses_responses_api(
            EnvConfig.ADVAN_MODEL,
            EnvConfig.ADVAN_MODEL_PROVIDER,
        )
        reasoning = chat_reasoning_kwargs(
            EnvConfig.ADVAN_MODEL,
            EnvConfig.ADVAN_MODEL_PROVIDER,
            EnvConfig.ADVANCED_REASONING_EFFORT if capability is None else capability,
            responses_fallback=EnvConfig.AGENT_CAPABILITY if capability is None and uses_responses_api else None,
        )
        model_kwargs: dict = {
            "model": EnvConfig.ADVAN_MODEL,
            "streaming": False,
            "max_retries": 0,
            "timeout": EnvConfig.AGENT_LLM_TIMEOUT_SECONDS,
            "provider": EnvConfig.ADVAN_MODEL_PROVIDER,
            "tags": ["hyperbot:main"],
            **reasoning,
        }
        if uses_responses_api:
            model_kwargs["verbosity"] = "low"
        model_kwargs.update(
            _provider_request_overrides(
                model=EnvConfig.ADVAN_MODEL,
                provider=EnvConfig.ADVAN_MODEL_PROVIDER,
                workspace_key=workspace_key,
            )
        )
        model_kwargs["hosted_web"] = allow_native_web_search
        model = create_agent_model(**model_kwargs)
        working_dir = getattr(self, "working_dir", os.path.join(os.getcwd(), "cache", "sandbox"))
        thread_id = thread_id_override or agent_thread_id(user_id, group_id)
        if not isinstance(thread_id, uuid.UUID):
            thread_id = uuid.uuid5(namespace=uuid.NAMESPACE_OID, name=str(thread_id))
        qq_group = conversation is not None and conversation.platform == "qq" and group_id is not None
        workspace_dir, memory_dir = prepare_workspace(working_dir, workspace_key)
        profile: PromptProfile
        if job_prompt is not None:
            profile = job_prompt
        else:
            profile = "qq" if conversation is None or conversation.platform == "qq" else "chat"
        system_prompt = self.load_system_prompt(group_id) if profile == "qq" else self.load_system_prompt(profile=profile)

        native_search = allow_local_tools and provider_supports_tool_search(
            EnvConfig.ADVAN_MODEL, EnvConfig.ADVAN_MODEL_PROVIDER,
        )
        effective_tools = []
        skill_tools = []
        if allow_local_tools:
            effective_tools = _stable_named_items(selected_tools)
            if profile == "scheduled-task":
                effective_tools = [tool for tool in effective_tools if tool.name != "send_plain_text"]
            if allow_silent_reply:
                effective_tools = _stable_named_items([*effective_tools, skip_reply])
            # Apply after merging adapter overrides so broad QQ capabilities cannot re-add deferred tools.
            split = getattr(agent_tools, "split_qq_tools", None)
            if profile == "qq" and not native_search and callable(split):
                effective_tools, skill_tools = split(effective_tools)
            direct_tool_names = {tool.name for tool in effective_tools}
            skill_tools = _merge_named_items(
                skill_tools,
                (tool for tool in getattr(agent_tools, "skill_tools", ()) if tool.name not in direct_tool_names),
            )
            # QQ chats have a complete user-owned QQ scope. Keep common
            # platform tools in the first snapshot so a model does not need to
            # discover a skill before handling a reminder, file, account or
            # media request. Group management and professional skills remain
            # on demand to keep the QA path focused.
            is_qq_scope = group_id is None or (
                conversation is not None and conversation.platform == "qq"
            )
            if profile == "qq" and is_qq_scope:
                metadata = getattr(agent_tools, "tool_metadata", {})

                def is_common_default(tool):
                    module = metadata.get(tool.name, {}).get("module") if isinstance(metadata, dict) else None
                    return module in _QQ_COMMON_DEFAULT_MODULES or tool.name in _QQ_COMMON_DEFAULT_NAMES

                default_tools = [tool for tool in skill_tools if is_common_default(tool)]
                if default_tools:
                    effective_tools = _merge_named_items(effective_tools, default_tools)
                    skill_tools = [tool for tool in skill_tools if not is_common_default(tool)]
        if allowed_capture_tools:
            for restricted_tool in _stable_named_items(agent_tools.restricted_tools):
                if restricted_tool.name in allowed_capture_tools:
                    effective_tools.append(restricted_tool)
                    logger.info(f"用户明确请求浏览器捕获工具，已暴露: {restricted_tool.name}")
        else:
            logger.debug("用户未请求截图/录屏，restricted 工具未暴露")

        supported, search_reason = native_web_search_support(
            EnvConfig.ADVAN_MODEL, EnvConfig.ADVAN_MODEL_PROVIDER,
        )
        search_middleware = None
        if allow_native_web_search and supported:
            bot_user_id = conversation.account_id if conversation and conversation.platform == "qq" else None
            search_middleware = native_web_search_middleware(
                EnvConfig.ADVAN_MODEL, EnvConfig.ADVAN_MODEL_PROVIDER,
                user_text=user_text or "", user_id=str(user_id), bot_user_id=bot_user_id,
            )
            logger.info("主 Agent 已挂载服务端联网工具: %s", search_reason)
        else:
            system_prompt += standalone_web_search_hint({tool.name for tool in effective_tools})
            if uses_responses_api and allow_native_web_search:
                logger.warning("主 Agent 使用 Responses API，但未挂载服务端原生联网工具: %s", search_reason)
            else:
                logger.debug("当前请求未挂载服务端原生联网工具: %s", search_reason)
        document_subagent = None
        if group_qa:
            system_prompt += (
                "\n本轮为群聊问答。用已开放的工具直接回答，勿声称已执行未获授权的操作。"
                "只有用户确实要发起写操作或多步任务时，才提示单独发送 /群助手 执行 目标。"
            )
        elif allow_local_tools:
            document_subagent = getattr(self, "document_subagent", None)
        if document_subagent:
            system_prompt += (
                "\n简单查找、短文阅读和结果核对由主代理直接完成。仅在大型文档需分段分析或多文档对比时"
                "委派 document-agent，给出范围和目标，避免重复读取。"
            )

        messages = filter_messages_for_model_capabilities(
            messages,
            EnvConfig.ADVAN_MODEL,
            role="advanced",
        )
        current_id = messages[-1].get("id", "") if messages and isinstance(messages[-1], dict) else ""
        has_qq_history = isinstance(current_id, str) and current_id.startswith(QQ_TRIGGER_ID_PREFIX)
        from .private_turn import private_run
        scoped = private_run.get() if profile == "qq" and group_id is None else group
        session_window = None
        if has_qq_history or scoped:
            model_profile = catalog_model_profile(EnvConfig.ADVAN_MODEL, getattr(model, "system", "")) or {}
            session_window = SessionWindow(
                EnvConfig.SESSIONS.history_max_tokens, EnvConfig.SESSIONS.history_window_fraction,
                model_profile.get("max_input_tokens"),
            )
            messages = [*compact_history(messages[:-1], messages[-1]), messages[-1]]
        recalled_paths: list[str] = []
        blocked_virtual_paths: list[str] = []
        if qq_group:
            from utils.database import get_engine
            from utils.database.qq_lifecycle import QqLifecycleStore

            if has_qq_history:
                recalled_paths = await QqLifecycleStore(get_engine()).recalled_attachment_paths(int(conversation.account_id), group_id)
            blocked_virtual_paths = ["/conversation_history/", "/.qq-turn/", *recalled_paths]
        available_tools = [*effective_tools, *skill_tools]
        is_read_only_tool = getattr(agent_tools, "is_read_only_tool", None) if available_tools else None
        read_only_tools = [
            *WEB_SEARCH_TOOL_NAMES, "get_recent_conversation", "search_messages", "get_history_messages",
        ]
        read_only_tools.extend(
            tool.name for tool in available_tools
            if callable(is_read_only_tool) and is_read_only_tool(tool)
        )
        middleware: list[Any] = []
        if search_middleware is not None:
            middleware.append(search_middleware)
        hosted_middleware = provider_hosted_tools_middleware(
            EnvConfig.ADVAN_MODEL, EnvConfig.ADVAN_MODEL_PROVIDER, workspace_key=workspace_key,
        ) if allow_local_tools and (not scoped or scoped.scopes is None) else None
        if hosted_middleware is not None:
            middleware.append(hosted_middleware)
        middleware.append(MediaInputs(
            EnvConfig.ADVAN_MODEL, role="advanced",
            max_images=EnvConfig.MAX_INLINE_IMAGES, max_bytes=EnvConfig.MAX_INLINE_MEDIA_BYTES,
        ))
        start_time = time.time()
        logger.info("Agent 启动 runtime=pydantic_ai 思考等级: %s 用户: %s (ID: %s)",
                    reasoning.get("reasoning_effort", "default"), user_name, user_id)
        config: dict[str, Any] = {
            "metadata": {"hyperbot_run_id": current_run_id.get()},
            "configurable": {
                "thread_id": thread_id,
                **({"blocked_virtual_paths": blocked_virtual_paths} if blocked_virtual_paths else {}),
                "user_id": user_id,
                "group_id": group_id,
                "group_member_role": group_member_role,
                **({"bot_user_id": conversation.account_id} if conversation is not None and conversation.platform == "qq" else {}),
                "workspace_dir": workspace_dir,
                "virtual_roots": {
                    f"/memory/{workspace_key}/": memory_dir,
                    "/": workspace_dir,
                },
            }
        }
        runtime_context = AgentContext(
            user_id=str(user_id),
            group_id=group_id,
            group_member_role=group_member_role,
            workspace_dir=workspace_dir,
            conversation=conversation,
            principal=principal,
            capabilities=capabilities,
        )
        input_data: Any = {
            "messages": messages,
            "user_id": user_id,
            "group_id": group_id,
            "image_inputs": image_inputs or [],
            "audio_inputs": audio_inputs or [],
            "video_inputs": video_inputs or [],
            "suppress_reply": False,
        }
        skill_names = list(pinned_skills)
        if skill_tools and _ens_prefix.get() == "vep":
            skill_names.append("ens-weather")
        if skill_names:
            input_data["pinned_skills"] = list(dict.fromkeys(skill_names))
        from .pydantic_runtime import run_pydantic
        response = await run_pydantic(
            model=model, system_prompt=system_prompt, tools=effective_tools, skill_tools=skill_tools,
            middleware=middleware, state=input_data, context=runtime_context, config=config,
            document=document_subagent, memory_dir=memory_dir, profile=profile,
            session_window=session_window,
            read_only_tools=frozenset(read_only_tools),
            mcp_loader=getattr(agent_tools, "native_toolsets", None) if allow_local_tools else None,
            native_search=native_search,
            allow_local_tools=allow_local_tools, reporter=progress_reporter,
        )
        if response is None:
            response = {}
        should_reply = not bool(response.get("suppress_reply", False))
        artifacts = (
            await ChatEngine.extract_artifacts(response) if should_reply else []
        )
        if should_reply and hosted_middleware is not None:
            artifacts.extend(await hosted_middleware.additional_artifacts(model, response.get("messages", [])))
        ai_messages = [message for message in response.get("messages", []) if getattr(message, "type", None) == "ai"]
        if should_reply:
            final_response = (
                ai_messages[-1]
                if ai_messages
                else reply("智能代理处理完成，但没有生成响应。")
            )
        else:
            final_response = reply("")

        processing_time = time.time() - start_time
        logger.info(f"Agent烤熟了~🥓 (耗时: {processing_time:.2f}s)")
        await emit_progress(
            progress_reporter,
            ProgressEvent(type="done", message="Agent 已完成", detail={"success": True}),
        )

        return {
            "response": {"messages": result_messages(
                response.get("messages", []), final_response, include_messages=include_messages, rich=profile == "qq"
            )},
            "total_time": processing_time,
            "artifacts": artifacts,
            "uni_messages": artifacts,
            "should_reply": should_reply,
        }
