"""Shared HyperBot QQ turn preparation, Harness execution and result extraction."""

import hashlib
import logging
import os
import time
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import BaseModel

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
from utils.providers import standalone_web_search_hint
from utils.qq_services import QqServices, default_qq_services
from utils.task_list_reply import result_messages
from utils.tool_registry import tool

from .artifacts import artifact_from_mapping, legacy_artifacts
from .capture import detect_browser_capture_intent
from .execution import managed_agent_turn
from .inputs import filter_messages_for_model_capabilities
from .media_inputs import MediaInputs
from .progress import (
    ProgressEvent,
    ProgressReporter,
    emit_progress,
)
from .prompts import JobPrompt, PromptProfile, document_guidance
from .prompts import load_system_prompt as compose_system_prompt
from .runtime import conversation_workspace_key, normalize_workspace_key
from .session_context import QQ_TRIGGER_ID_PREFIX, SessionWindow, compact_history
from .subagents import build_document_spec
from .transcript import reply
from .workspace import prepare_workspace

logger = logging.getLogger(__name__)


_QQ_COMMON_DEFAULT_MODULES = frozenset(
    {"milky_file", "milky_friend", "milky_system", "paint", "video", "speech", "reminder", "scheduled_task"}
)
_QQ_COMMON_DEFAULT_NAMES = frozenset({"get_paint", "get_video", "get_speech"})


def _native_media_artifact(block: object) -> AgentArtifact | None:
    """Convert a model-native media block into a platform-neutral artifact."""

    if not isinstance(block, Mapping):
        return None
    return artifact_from_mapping(block)


def _ai_media_artifacts(message, *, final: bool):
    blocks = getattr(message, "content", None)
    if not isinstance(blocks, (list, tuple)):
        return
    for block in blocks:
        # Intermediate model calls may finish a hosted image before requesting a local tool.
        if not final and not (isinstance(block, Mapping) and block.get("type") == "image" and block.get("base64")):
            continue
        if artifact := _native_media_artifact(block):
            yield artifact


@tool
def skip_reply(
    reason: Literal[
        "not_addressed",
        "conversation_complete",
        "duplicate_or_stale",
        "would_interrupt",
    ],
    state: AgentState,
) -> Any:
    """在无需打扰群聊时结束本轮且不发送任何回复。

    仅当消息没有明确询问或点名你、话题已经自然结束、内容重复/过时，或回复会打断
    他人对话时使用。应在调用任何发送或写入工具之前选择；不要用它拒绝正常请求。
    私聊和明确点名场景不会提供此工具。
    """
    from .pydantic_tools import EndTurn

    state["suppress_reply"] = True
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


def _main_model_kwargs(
    capability: str | None, *, workspace_key: str, uses_responses_api: bool, allow_native_web_search: bool,
) -> dict[str, Any]:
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
    return model_kwargs


def _promote_common_tools(direct: list, deferred: list, registry) -> tuple[list, list]:
    """Offer common QQ operations immediately, leaving specialized skills on demand."""
    metadata = getattr(registry, "tool_metadata", {})
    common, remaining = [], []
    for item in deferred:
        module = metadata.get(item.name, {}).get("module") if isinstance(metadata, dict) else None
        if module in _QQ_COMMON_DEFAULT_MODULES or item.name in _QQ_COMMON_DEFAULT_NAMES:
            common.append(item)
        else:
            remaining.append(item)
    return (_merge_named_items(direct, common) if common else direct), remaining


def _tool_snapshot(
    selected_tools, *, registry, profile: PromptProfile, native_search: bool, allow_local_tools: bool,
    allow_silent_reply: bool, allowed_capture_tools, common_qq_tools: bool,
) -> tuple[list, list]:
    if not allow_local_tools:
        return [], []
    skill_tools = []
    effective_tools = _stable_named_items(selected_tools)
    if allow_silent_reply:
        effective_tools = _stable_named_items([*effective_tools, skip_reply])
    # Apply after merging adapter overrides so broad QQ capabilities cannot re-add deferred tools.
    split = getattr(registry, "split_qq_tools", None)
    if profile == "qq" and not native_search and callable(split):
        effective_tools, skill_tools = split(effective_tools)
    direct_tool_names = {tool.name for tool in effective_tools}
    skill_tools = _merge_named_items(
        skill_tools,
        (tool for tool in getattr(registry, "skill_tools", ()) if tool.name not in direct_tool_names),
    )
    if profile == "qq" and common_qq_tools:
        effective_tools, skill_tools = _promote_common_tools(effective_tools, skill_tools, registry)
    if allowed_capture_tools:
        for restricted_tool in _stable_named_items(registry.restricted_tools):
            if restricted_tool.name in allowed_capture_tools:
                effective_tools.append(restricted_tool)
                logger.info(f"用户明确请求浏览器捕获工具，已暴露: {restricted_tool.name}")
    else:
        logger.debug("用户未请求截图/录屏，restricted 工具未暴露")
    return effective_tools, skill_tools


def _configure_web_search(
    system_prompt: str, effective_tools: list, *, allow_native_web_search: bool, uses_responses_api: bool,
):
    supported, search_reason = native_web_search_support(
        EnvConfig.ADVAN_MODEL, EnvConfig.ADVAN_MODEL_PROVIDER,
    )
    search_middleware = None
    if allow_native_web_search and supported:
        search_middleware = native_web_search_middleware(EnvConfig.ADVAN_MODEL, EnvConfig.ADVAN_MODEL_PROVIDER)
        logger.info("主 Agent 已挂载服务端联网工具: %s", search_reason)
    else:
        system_prompt += standalone_web_search_hint({tool.name for tool in effective_tools})
        if uses_responses_api and allow_native_web_search:
            logger.warning("主 Agent 使用 Responses API，但未挂载服务端原生联网工具: %s", search_reason)
        else:
            logger.debug("当前请求未挂载服务端原生联网工具: %s", search_reason)
    return system_prompt, search_middleware


async def _session_inputs(
    messages, model, *, scoped, conversation: ConversationRef | None, group_id: int | None,
    qq_services: QqServices | None,
):
    messages = filter_messages_for_model_capabilities(
        messages,
        EnvConfig.ADVAN_MODEL,
        role="advanced",
    )
    current_id = messages[-1].get("id", "") if messages and isinstance(messages[-1], dict) else ""
    has_qq_history = isinstance(current_id, str) and current_id.startswith(QQ_TRIGGER_ID_PREFIX)
    session_window = None
    if messages and (has_qq_history or scoped):
        model_profile = catalog_model_profile(EnvConfig.ADVAN_MODEL, getattr(model, "system", "")) or {}
        session_window = SessionWindow(
            EnvConfig.SESSIONS.history_max_tokens, EnvConfig.SESSIONS.history_window_fraction,
            model_profile.get("max_input_tokens"),
        )
        messages = [*compact_history(messages[:-1], messages[-1]), messages[-1]]
    recalled_paths: list[str] = []
    blocked_virtual_paths: list[str] = []
    if conversation is not None and conversation.platform == "qq" and group_id is not None:
        if has_qq_history:
            services = qq_services if qq_services is not None else default_qq_services()
            recalled_paths = await services.recalled_attachment_paths(int(conversation.account_id), group_id)
        blocked_virtual_paths = ["/conversation_history/", "/.qq-turn/", *recalled_paths]
    return messages, session_window, tuple(blocked_virtual_paths)


def _read_only_tools(available_tools: list, registry) -> frozenset[str]:
    # A tool name supplied by an adapter is not evidence of idempotence.
    if not available_tools or not callable(check := getattr(registry, "is_read_only_tool", None)):
        return frozenset()
    return frozenset(item.name for item in available_tools if check(item))


def _final_reply(transcript: list):
    for message in reversed(transcript):
        if getattr(message, "role", None) == "assistant":
            return message
    return reply("智能代理处理完成，但没有生成响应。")


def _turn_output(response, *, should_reply, include_messages, rich, output_schema):
    transcript = response.get("messages", [])
    final = _final_reply(transcript) if should_reply else reply("")
    output: dict[str, Any] = {
        "messages": result_messages(transcript, final, include_messages=include_messages, rich=rich),
    }
    if output_schema is not None:
        output["structured_response"] = response.get("structured_response")
    return output


class ChatEngine:
    def __init__(self, *, qq_services: QqServices | None = None):
        self._qq_services = qq_services
        self._component_revision = None

    def __getattr__(self, name):
        if name in {"tools", "document_subagent"} and "_component_revision" in self.__dict__:
            self._build_components()
            return self.__dict__[name]
        raise AttributeError(name)

    def _build_components(self, registry=None):
        registry = agent_tools if registry is None else registry
        self.tools = _stable_named_items(registry.direct_tools)
        self.document_subagent = build_document_spec()
        self._component_revision = EnvConfig.REVISION

    def _tools_for_capabilities(self, capabilities: frozenset[str], registry=None) -> list:
        """Select a tool snapshot for an explicit platform capability set.

        Empty capabilities select the default tools for scheduled tasks and direct callers.
        Injected registries may expose only ``direct_tools``.
        """

        default_tools = getattr(self, "tools", [])
        if not capabilities:
            return default_tools
        direct_for = getattr(agent_tools if registry is None else registry, "direct_tools_for", None)
        if callable(direct_for):
            return _stable_named_items(direct_for(capabilities))
        return default_tools

    async def _prepare_components(self, *, with_document: bool = True, registry=None):
        if "_component_revision" not in self.__dict__:
            return
        registry = agent_tools if registry is None else registry
        # A tools-only turn must leave the full model revision pending.
        if with_document and self._component_revision != EnvConfig.REVISION:
            self._build_components(registry)
        else:
            self.tools = _stable_named_items(registry.direct_tools)

    async def _turn_tools(self, scoped, allow_local_tools, user_text, capabilities, tool_overrides, registry):
        if not allow_local_tools:
            return [], set(), None
        capture = not scoped or scoped.allow_business("webpage_screenshot", False)
        allowed_capture_tools = await detect_browser_capture_intent(user_text) if capture else set()
        with_document = not scoped or scoped.can_delegate
        await self._prepare_components(with_document=with_document, registry=registry)
        selected = self._tools_for_capabilities(capabilities, registry)
        if tool_overrides:
            selected = _merge_named_items(selected, tool_overrides)
        document = getattr(self, "document_subagent", None) if with_document else None
        return selected, allowed_capture_tools, document

    @staticmethod
    def load_system_prompt(
        group_id: int | None = None,
        *,
        profile: PromptProfile = "qq",
        qq_services: QqServices | None = None,
    ) -> str:
        system_prompt = compose_system_prompt(group_id, profile=profile, qq_services=qq_services)
        if profile != "daily-news":
            system_prompt += "\n优先用 load_capability(id=技能名) 加载对应技能，下一步再调用其工具。"
            if profile != "scheduled-task":
                system_prompt += "查文件内容优先用 search_files。长文件用 read_file(path=虚拟路径, limit=120) 定位，再按需分页。"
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
        final_assistant = next((msg for msg in reversed(response_messages) if getattr(msg, "role", None) == "assistant"), None)
        last_user = next((
            i for i in reversed(range(len(response_messages)))
            if getattr(response_messages[i], "role", None) == "user"
            and not getattr(response_messages[i], "context_source", None)
        ), -1)
        for index, message in enumerate(response_messages):
            if index > last_user and getattr(message, "role", None) == "assistant":
                artifacts.extend(_ai_media_artifacts(message, final=message is final_assistant))
            if getattr(message, "role", None) != "tool":
                continue
            raw_artifact = getattr(message, "artifact", None)
            if raw_artifact is None:
                continue
            tool_name = getattr(message, "name", "unknown")
            extracted = list(legacy_artifacts(raw_artifact))
            if extracted:
                artifacts.extend(extracted)
                logger.info("📤 提取中性媒体工件: %s - 数量: %s", tool_name, len(extracted))

        logger.info("📨 总共提取到 %s 个中性媒体工件", len(artifacts))
        return artifacts

    @managed_agent_turn
    async def chat_agent(
        self,
        messages,
        user_id,
        user_name,
        capability: str | None = None,
        group_id: int | None = None,
        image_inputs: list[bytes] | None = None,
        audio_inputs: list[bytes] | None = None,
        video_inputs: list[bytes] | None = None,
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
        output_schema: type[BaseModel] | None = None,
    ):
        from .entry_policy import EntryPolicy
        from .pydantic_runtime import run_pydantic

        is_qq = conversation is None or conversation.platform == "qq"
        profile: PromptProfile = job_prompt or ("qq" if is_qq else "chat")
        entry = EntryPolicy.resolve(profile, user_id, group_id)
        scoped = entry.scope
        qq_task, notice = await entry.prepare_task(conversation, allow_local_tools)
        if notice:
            await emit_progress(progress_reporter, ProgressEvent("done", "Agent 已完成", detail={"success": True}))
            return {
                "response": {"messages": [reply(notice)]}, "should_reply": True,
                "artifacts": [], "uni_messages": [],
            }
        if qq_task and qq_task.recovery:
            allow_local_tools = allow_native_web_search = False
            pinned_skills = ()
        if scoped:
            allow_native_web_search = allow_native_web_search and scoped.permits("web")
        registry = _tool_registry.standalone_tools() if profile == "chat" and allow_local_tools else agent_tools
        selected_tools, allowed_capture_tools, document_subagent = await self._turn_tools(
            scoped, allow_local_tools, user_text, capabilities, tool_overrides, registry,
        )
        workspace_key = normalize_workspace_key(
            workspace_key_override or conversation_workspace_key(user_id, group_id)
        )
        uses_responses_api = provider_uses_responses_api(
            EnvConfig.ADVAN_MODEL,
            EnvConfig.ADVAN_MODEL_PROVIDER,
        )
        model_kwargs = _main_model_kwargs(
            capability, workspace_key=workspace_key, uses_responses_api=uses_responses_api,
            allow_native_web_search=allow_native_web_search,
        )
        model = create_agent_model(**model_kwargs)
        working_dir = getattr(self, "working_dir", os.path.join(os.getcwd(), "cache", "sandbox"))
        qq_group = conversation is not None and conversation.platform == "qq" and group_id is not None
        workspace_dir, memory_dir = prepare_workspace(working_dir, workspace_key)
        qq_services = getattr(self, "_qq_services", None) if is_qq else None
        if profile != "qq":
            system_prompt = self.load_system_prompt(profile=profile)
        elif qq_services is not None:
            system_prompt = self.load_system_prompt(group_id, qq_services=qq_services)
        else:
            system_prompt = self.load_system_prompt(group_id)

        native_search = allow_local_tools and provider_supports_tool_search(
            EnvConfig.ADVAN_MODEL, EnvConfig.ADVAN_MODEL_PROVIDER,
        )
        effective_tools, skill_tools = _tool_snapshot(
            selected_tools, registry=registry, profile=profile, native_search=native_search,
            allow_local_tools=allow_local_tools, allow_silent_reply=allow_silent_reply,
            allowed_capture_tools=allowed_capture_tools, common_qq_tools=group_id is None or qq_group,
        )
        system_prompt, search_middleware = _configure_web_search(
            system_prompt, effective_tools, allow_native_web_search=allow_native_web_search,
            uses_responses_api=uses_responses_api,
        )
        system_prompt += entry.guidance()

        if document_subagent:
            system_prompt += "\n" + document_guidance(can_ask=qq_task is not None and not qq_task.recovery)

        messages, session_window, blocked_virtual_paths = await _session_inputs(
            messages, model, scoped=scoped, conversation=conversation, group_id=group_id,
            qq_services=qq_services,
        )
        read_only_tools = _read_only_tools([*effective_tools, *skill_tools], registry)
        hosted_middleware = provider_hosted_tools_middleware(
            EnvConfig.ADVAN_MODEL, EnvConfig.ADVAN_MODEL_PROVIDER, workspace_key=workspace_key,
        ) if allow_local_tools and (not scoped or scoped.scopes is None) else None
        middleware = [policy for policy in (search_middleware, hosted_middleware) if policy is not None]
        middleware.append(MediaInputs(
            EnvConfig.ADVAN_MODEL, role="advanced",
            max_images=EnvConfig.MAX_INLINE_IMAGES, max_bytes=EnvConfig.MAX_INLINE_MEDIA_BYTES,
        ))
        start_time = time.time()
        logger.info("Agent 启动 runtime=pydantic_ai 思考等级: %s 用户: %s (ID: %s)",
                    model_kwargs.get("reasoning_effort", "default"), user_name, user_id)
        runtime_context = AgentContext(
            virtual_roots={f"/memory/{workspace_key}/": memory_dir},
            blocked_virtual_paths=blocked_virtual_paths,
            user_id=str(user_id),
            group_id=group_id,
            group_member_role=group_member_role,
            workspace_dir=workspace_dir,
            conversation=conversation,
            principal=principal,
            capabilities=capabilities,
            qq_services=qq_services,
        )
        input_data: Any = {
            "messages": messages,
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
        response = await run_pydantic(
            model=model, system_prompt=system_prompt, tools=effective_tools, skill_tools=skill_tools,
            middleware=middleware, state=input_data, context=runtime_context,
            document=document_subagent, memory_dir=memory_dir, profile=profile,
            session_window=session_window, qq_task=qq_task, output_schema=output_schema,
            read_only_tools=read_only_tools,
            mcp_loader=getattr(registry, "native_toolsets", None) if allow_local_tools else None,
            native_search=native_search,
            allow_local_tools=allow_local_tools, reporter=progress_reporter,
        )
        response = response or {}
        should_reply = not response.get("suppress_reply", False)
        artifacts = await ChatEngine.extract_artifacts(response) if should_reply else []
        if should_reply and hosted_middleware is not None:
            artifacts.extend(await hosted_middleware.additional_artifacts(model, response.get("messages", [])))
        output = _turn_output(
            response, should_reply=should_reply, include_messages=include_messages,
            rich=profile == "qq", output_schema=output_schema,
        )

        processing_time = time.time() - start_time
        logger.info(f"Agent烤熟了~🥓 (耗时: {processing_time:.2f}s)")
        await emit_progress(
            progress_reporter,
            ProgressEvent(type="done", message="Agent 已完成", detail={"success": True}),
        )

        return {
            "response": output,
            "total_time": processing_time,
            "artifacts": artifacts,
            "uni_messages": artifacts,
            "should_reply": should_reply,
        }
