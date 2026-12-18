"""Graph-only middleware, state and hooks, loaded on explicit opt-in."""

from collections.abc import Mapping
from typing import Any

from deepagents import (
    FilesystemMiddleware,
    FilesystemPermission,
    MemoryMiddleware,
)
from deepagents.graph import DeepAgentState
from langchain.agents.middleware import (
    AgentMiddleware,
    FilesystemFileSearchMiddleware,
    ModelCallLimitMiddleware,
    ModelRetryMiddleware,
    PIIMiddleware,
    ProviderToolSearchMiddleware,
    ToolCallLimitMiddleware,
    hook_config,
)
from wcmatch import glob

from utils.agent_context import FrontierAgentState
from utils.configs import EnvConfig
from utils.harness_profiles import register_frontier_harness_profiles

from .media_inputs import MediaInputs
from .prompts import build_workspace_soul_prompt
from .session_context import SessionHistory
from .skill_tools import CompactSkillsMiddleware, TurnSkillsMiddleware
from .tool_errors import tool_error_middleware
from .workspace import SKILLS_BACKEND_PATH

register_frontier_harness_profiles()


class GraphState(DeepAgentState, FrontierAgentState):
    """Add Deep Agents reducers only for the optional runtime."""


class SilentReplyMiddleware(AgentMiddleware):
    """End the graph immediately after ``skip_reply`` updates agent state."""

    @hook_config(can_jump_to=["end"])
    def before_model(self, state: Mapping[str, object], runtime) -> dict[str, Any] | None:
        del runtime
        if state.get("suppress_reply"):
            return {"jump_to": "end"}
        return None


class MediaInputMiddleware(MediaInputs, AgentMiddleware):
    def wrap_model_call(self, request, handler):
        return handler(self._request(request))

    async def awrap_model_call(self, request, handler):
        return await handler(self._request(request))


class SessionHistoryMiddleware(SessionHistory, AgentMiddleware):
    def wrap_model_call(self, request, handler):
        return handler(self._request(request))

    async def awrap_model_call(self, request, handler):
        return await handler(self._request(request))


def graph_policies(*, read_only_tools, backend, qq_group, recalled_paths, workspace_dir, workspace_key,
                   profile, allow_silent_reply, native_search, effective_tools):
    middleware = []
    soul_path = None
    middleware.extend([
        PIIMiddleware("api_key", detector=r"sk-[a-zA-Z0-9]{32}", strategy="mask"),
        tool_error_middleware(read_only_tools=[*read_only_tools, "ls", "glob", "grep", "read_file"]),
        ModelCallLimitMiddleware(run_limit=EnvConfig.AGENT_MODEL_CALL_LIMIT, exit_behavior="error"),
        ToolCallLimitMiddleware(run_limit=EnvConfig.AGENT_TOOL_CALL_LIMIT, exit_behavior="error"),
    ])
    middleware.append(ModelRetryMiddleware(on_failure="error"))
    filesystem_permissions = [FilesystemPermission(
        operations=["write"], paths=[SKILLS_BACKEND_PATH, f"{SKILLS_BACKEND_PATH}/**"], mode="deny",
    )]
    if qq_group:
        filesystem_permissions.append(FilesystemPermission(
            operations=["read", "write"], mode="deny",
            paths=["/conversation_history", "/conversation_history/**", *(glob.escape(path) for path in recalled_paths)],
        ))
    middleware.extend([
        FilesystemMiddleware(backend=backend, offload_binary_content=True, permissions=filesystem_permissions),
        FilesystemFileSearchMiddleware(root_path=workspace_dir),
    ])
    if profile != "daily-news":
        soul_path = f"/memory/{workspace_key}/SOUL.md"
        middleware.append(MemoryMiddleware(
            backend=backend,
            sources=[soul_path],
            add_cache_control=True,
            system_prompt=build_workspace_soul_prompt(soul_path),
        ))
    if allow_silent_reply:
        middleware.append(SilentReplyMiddleware())
    if native_search:
        middleware.append(
            ProviderToolSearchMiddleware(
                searchable_tools=[tool for tool in effective_tools if tool.name != "skip_reply"]
            )
        )
    return middleware, filesystem_permissions, soul_path


def bind_skills(middleware, backend, skill_tools, profile, allow_local_tools, pinned_skills):
    # Only the isolated editor has a closed skill set. A pin in chat is additive.
    isolated_news = profile == "daily-news" and not allow_local_tools and pinned_skills == ("daily-news",)
    skill_sources = [f"{SKILLS_BACKEND_PATH}/daily-news" if isolated_news else SKILLS_BACKEND_PATH]
    if skill_tools:
        middleware.append(TurnSkillsMiddleware(backend=backend, sources=skill_sources, tools=skill_tools))
    elif not isolated_news:
        middleware.append(CompactSkillsMiddleware(backend=backend, sources=skill_sources))
    return skill_sources
