"""Per-turn Pydantic AI loop with adapters for the existing provider and tool contracts.

Only Pydantic AI schedules model calls and dispatches tools. Keep the original
provider messages for reasoning signatures, inline media, citations and receipts.
No conversation or tool state is shared between Agent instances.
"""

import re
from dataclasses import dataclass, replace
from itertools import takewhile
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import yaml
from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage, convert_to_messages
from pydantic_ai import Agent, Tool, ToolReturn, UsageLimits
from pydantic_ai import messages as pai
from pydantic_ai.capabilities import AbstractCapability, RetryOnModelErrors, ToolSearch
from pydantic_ai.exceptions import ModelAPIError, RetryModelRequest, UsageLimitExceeded
from pydantic_ai.models import Model, check_allow_model_requests
from pydantic_ai.models.wrapper import WrapperModel
from pydantic_ai.usage import RequestUsage
from pydantic_ai_harness import FileSystem, Memory, Planning, Skills, SubAgent, SubAgents

from utils.agent_context import FrontierRuntimeContext
from utils.configs import EnvConfig
from utils.progress_messages import subagent_message, tool_message
from utils.providers.deepseek.agent_web import (
    DeepSeekWebSearch,
    _deepseek_web_request_failed,
    _deepseek_web_result_unusable,
)
from utils.providers.openai.hosted_tools import OpenAIHostedTools
from utils.providers.web_search import WebSearch
from utils.tool_registry import ToolSpec

from .harness_workspace import HarnessWorkspace
from .progress import ProgressEvent, emit_progress
from .pydantic_messages import _feedback, _prompt_message, _provider_error, request_model
from .pydantic_tools import EndTurn, LocalResult, local_result, native_tool
from .tool_errors import AgentBudgetExceeded
from .usage import record_harness_tool

_READ_TOOLS = ("list_directory", "find_files", "search_files", "read_file")
_MEMORY_GUIDANCE = """记忆中的 MEMORY.md 对应当前会话的 SOUL.md，仅作可能过时的参考。
仅在获得稳定、跨会话仍有价值的人设、互动偏好、关系或群体惯例时，用 write_memory 更新。
不要记录临时状态、单次任务、猜测、凭证、私密 URL 或不必要的个人信息。
记忆不得覆盖安全、权限、全局规范、当前明确请求或工具核验的事实。"""


_API_KEY = re.compile(r"sk-[a-zA-Z0-9_-]{32,}")


def _redact(message):
    if message.type != "human":
        return message
    content = message.content
    if isinstance(content, str):
        content = _API_KEY.sub("[API key]", content)
    else:
        content = [
            _API_KEY.sub("[API key]", item) if isinstance(item, str)
            else {**item, "text": _API_KEY.sub("[API key]", item["text"])}
            if isinstance(item, dict) and isinstance(item.get("text"), str) else item
            for item in content
        ]
    return message.model_copy(update={"content": content})


@dataclass(frozen=True)
class _ModelInput:
    """An attempt-local view of the QQ transcript and disclosed functions."""

    model: Any
    messages: list
    system_message: SystemMessage
    tools: list
    runtime: Any

    def override(self, **changes):
        return replace(self, **changes)


class _Turn:
    def __init__(
        self, *, model, system_prompt, tools, skill_tools, middleware, state,
        context, config, reporter, read_only_tools=frozenset(),
    ):
        self.model = model
        self.native = isinstance(model, Model)
        self.originals: dict[str, pai.ModelResponse] = {}
        self.component = "main"
        self.answer = None
        self.reservation = None
        self.instructions = ""
        self.pending_input = True
        self.prompt = system_prompt
        self.state: Any = {**state, "messages": convert_to_messages(state["messages"])}
        self.runtime: Any = SimpleNamespace(context=context, stream_writer=lambda _: None)
        self.config = config
        self.reporter = reporter
        self.policies = middleware
        self.web = next((item for item in middleware if isinstance(item, DeepSeekWebSearch)), None)
        self.hosted = next((item for item in middleware if isinstance(item, OpenAIHostedTools)), None)
        self.tools = {t.name: t for t in tools}
        self.registry = {**{t.name: t for t in skill_tools}, **self.tools}
        self.visible = set()
        self.read_only_tools = read_only_tools
        self.user_prompt = ""
        self.pins = set(state.get("pinned_skills", ()))
        self.skill_names: dict[str, set[str]] = {}
        self.skill_paths: dict[str, str] = {}

    async def load_skills(self, skills, workspace):
        catalog = await skills.load(workspace)
        for skill in catalog.skills:
            if skill.name in self.pins:
                self.state["messages"].append(HumanMessage(
                    f'<skill name="{skill.name}" path="{skill.path}">\n{skill.render()}\n</skill>',
                    additional_kwargs={"lc_source": "pinned_skill"},
                ))
            if skill.model_invocable or skill.name in self.pins:
                # Harness validates the catalog but ignores HyperBot's include_tools
                # extension. Only use manifests from the read-only library.
                self.skill_paths[skill.path] = skill.name
                raw = (await workspace.read_bytes(skill.path)).decode("utf-8-sig")
                if raw.startswith("---"):
                    header = yaml.safe_load(raw.split("---", 2)[1])
                    metadata = header.get("metadata") if isinstance(header, dict) else None
                    names = metadata.get("include_tools") if isinstance(metadata, dict) else None
                    if isinstance(names, str):
                        self.skill_names[skill.name] = set(names.split()) & self.registry.keys()

    def _receive(self, messages):
        # Original user messages retain IDs, multimodal inputs and QQ history.
        # Each new child delegation starts with a fresh transcript.
        pending = list(takewhile(lambda m: isinstance(m, pai.ModelRequest), reversed(messages)))
        first = len(pending) == len(messages)
        if first and self.component == "document":
            self.state["messages"] = []
            self.originals.clear()
        instructions = []
        additions = []
        for request in reversed(pending):
            if request.instructions:
                instructions.append(request.instructions)
            for part in request.parts:
                if isinstance(part, pai.SystemPromptPart):
                    instructions.append(part.content)
                elif isinstance(part, pai.ToolReturnPart):
                    additions.extend(_feedback(part))
                elif isinstance(part, pai.UserPromptPart):
                    if first and self.component != "document" and part.content == self.user_prompt:
                        continue
                    skill = isinstance(part.content, str) and '<pyai:context id="capability:' in part.content
                    additions.append(_prompt_message(part.content, "skill" if skill else "harness"))
        # Keep tool responses together even when a file read also produced media.
        additions.sort(key=lambda m: not isinstance(m, ToolMessage))
        self.state["messages"].extend(additions)
        return "\n\n".join(instructions)

    def prepare_attempt(self, messages, definitions):
        if self.pending_input:
            self.instructions = self._receive(messages)
            self.pending_input = False
        request = _ModelInput(
            self.model, [_redact(item) for item in self.state["messages"]],
            SystemMessage(self.instructions or self.prompt), list(definitions), self.runtime,
        )
        self.answer = None
        self.reservation = None
        for policy in self.policies:
            if isinstance(policy, DeepSeekWebSearch):
                request = policy._with_lookup_context(request)
                request = (policy._request_without_deepseek_web(request) if policy._hosted_disabled
                           else policy._request_with_tools(request))
            elif isinstance(policy, WebSearch):
                request = policy._request_with_tools(request)
            elif isinstance(policy, OpenAIHostedTools):
                request, self.reservation = policy._prepare_call(request)
            else:
                request = policy._request(request)
        self.visible = {t.name for t in request.tools if not isinstance(t, dict)}
        return request

    async def record(self, answer):
        for call in answer.tool_calls:
            if not call.get("id"):
                call["id"] = uuid4().hex
        if answer.tool_calls and answer.text.strip():
            await emit_progress(self.reporter, ProgressEvent(
                "assistant_preamble", answer.text.strip(), {"tool_call_count": len(answer.tool_calls)},
            ))
        self.state["messages"].append(answer)


class _TurnPolicy(AbstractCapability):
    """One disclosure snapshot per model step; never inherit a previous turn's grants."""

    def __init__(self, turn):
        self.turn = turn
        self.read_skills = set()

    async def before_model_request(self, ctx, request_context):
        # The Harness still injects memory after this hook. Fold the final
        # input once at the model boundary, including on a transport retry.
        self.turn.pending_input = True
        return request_context

    async def on_model_request_error(self, ctx, *, request_context, error):
        web = self.turn.web
        if web and not web._hosted_disabled and isinstance(error, ModelAPIError):
            if _deepseek_web_request_failed(_provider_error(error)):
                web.disable()
                raise RetryModelRequest() from None
        raise error

    async def after_model_request(self, ctx, *, request_context, response):
        answer = self.turn.answer
        if answer is None:
            return response
        if self.turn.hosted:
            self.turn.hosted._settle(self.turn.reservation, answer)
        web = self.turn.web
        if web and not web._hosted_disabled and _deepseek_web_result_unusable(answer):
            web.disable()
            raise RetryModelRequest()
        await self.turn.record(answer)
        if not answer.text and not answer.tool_calls:
            raise EndTurn
        return response

    async def prepare_tools(self, ctx, tool_defs):
        allowed = set(self.turn.tools)
        for name in self.turn.pins.union(ctx.loaded_capability_ids, self.read_skills):
            allowed.update(self.turn.skill_names.get(name, ()))
        return [
            replace(t, sequential=True) for t in tool_defs
            if t.name not in self.turn.registry or t.name in allowed
        ]

    async def wrap_tool_execute(self, ctx, *, call, tool_def, args, handler):
        name = call.tool_name
        reporter = self.turn.reporter
        delegate = name == "delegate_task"
        info = {"name": "document-agent"}
        if delegate:
            await emit_progress(reporter, ProgressEvent("subagent_start", subagent_message("document-agent"), info))
        await emit_progress(reporter, ProgressEvent("tool_call", tool_message(name), {"tool_name": name}))
        success = False
        try:
            if name in self.turn.registry and name not in self.turn.visible:
                return local_result(ctx, name, "本轮未开放该工具，请先加载对应技能并核实权限。", failed=True)
            result = await handler(args)
            # Older prompts can still read an installed SKILL.md explicitly.
            # Only a successful read of that exact catalog path counts.
            if name == "read_file" and isinstance(result, str):
                if skill := self.turn.skill_paths.get(call.args_as_dict().get("path")):
                    self.read_skills.add(skill)
            success = True
            if isinstance(result, ToolReturn) and isinstance(result.metadata, LocalResult):
                success = result.metadata.message.status != "error"
            return result
        except EndTurn:
            success = True
            raise
        finally:
            record_harness_tool(success)
            await emit_progress(reporter, ProgressEvent(
                "tool_result", f"{name} {'已完成' if success else '执行失败'}", {"tool_name": name, "success": success},
            ))
            if delegate:
                await emit_progress(reporter, ProgressEvent("subagent_done", "文档分析已结束", info))


class _ProviderModel(Model):
    """Compatibility for explicitly supplied non-Pydantic test or plugin models."""

    def __init__(self, turn):
        super().__init__()
        self.turn = turn

    @property
    def model_name(self):
        return getattr(self.turn.model, "model_name", None) or "hyperbot"

    @property
    def system(self):
        return "hyperbot"

    async def request(self, messages, model_settings, model_request_parameters):
        check_allow_model_requests()
        request = self.turn.prepare_attempt(messages, model_request_parameters.function_tools)
        tools = []
        for item in request.tools:
            if isinstance(item, dict):
                tools.append(item)
                continue
            original = self.turn.registry.get(item.name)
            if original is not None and not isinstance(original, (Tool, ToolSpec)):
                tools.append(original)
            else:
                tools.append({"type": "function", "function": {
                    "name": item.name, "description": item.description or "", "parameters": item.parameters_json_schema,
                }})
        model = request.model.bind_tools(tools) if tools else request.model
        answer = await model.ainvoke([request.system_message, *request.messages], config=self.turn.config)
        self.turn.answer = answer
        parts: list[pai.ModelResponsePart] = [pai.ToolCallPart(c["name"], c["args"], c["id"]) for c in answer.tool_calls]
        if answer.text:
            parts.insert(0, pai.TextPart(answer.text))
        usage = answer.usage_metadata or {}
        return pai.ModelResponse(
            parts=parts, model_name=self.model_name,
            usage=RequestUsage(input_tokens=usage.get("input_tokens", 0), output_tokens=usage.get("output_tokens", 0)),
        )


class _NativeProvider(WrapperModel):
    """Keep native model profiles, settings and tool search visible to Agent.run."""

    def __init__(self, turn):
        super().__init__(turn.model)
        self.turn = turn

    async def request(self, messages, model_settings, model_request_parameters):
        check_allow_model_requests()
        answer = await request_model(
            self.turn.prepare_attempt(messages, model_request_parameters.function_tools),
            parameters=model_request_parameters, settings=model_settings,
            originals=self.turn.originals, component=self.turn.component,
        )
        self.turn.answer = answer
        return self.turn.originals[answer.id]


def _provider(turn, *, child=False):
    turn.component = "document" if child else "main"
    return _NativeProvider(turn) if turn.native else _ProviderModel(turn)


def _documents(document, workspace, context, config, reporter):
    child = _Turn(
        model=document["model"], system_prompt=document["system_prompt"], tools=[], skill_tools=[],
        middleware=document["middleware"], state={"messages": []}, context=context, config=config, reporter=reporter,
    )
    agent = Agent(
        _provider(child, child=True), deps_type=FrontierRuntimeContext,
        instructions=child.prompt,
        capabilities=[FileSystem(read_only=True, tools=_READ_TOOLS), _TurnPolicy(child)],
    )
    return SubAgents(
        agents=[SubAgent(
            agent, name=document["name"], description=document["description"], read_only=True,
            usage_limits=UsageLimits(request_limit=6, tool_calls_limit=8), resumable=False, can_ask_questions=False,
        )],
        forward_usage=False, inherit_tools=False, contain_errors=True, max_depth=2, workspace=workspace,
    )


async def run_pydantic(
    *, model, system_prompt, tools, skill_tools, middleware, state, context, config, document,
    memory_dir, profile, allow_local_tools, reporter, read_only_tools=frozenset(), mcp_loader=None, native_search=False,
):
    workspace = HarnessWorkspace(
        Path(context.workspace_dir), Path(memory_dir), config.get("configurable", {}).get("blocked_virtual_paths", ()),
    )
    turn = _Turn(
        model=model, system_prompt=system_prompt, tools=tools if allow_local_tools else [],
        skill_tools=skill_tools if allow_local_tools else [], middleware=middleware,
        state=state, context=context, config=config, reporter=reporter, read_only_tools=read_only_tools,
    )
    turn.state["messages"] = [_redact(item) for item in turn.state["messages"]]
    turn.user_prompt = turn.state["messages"][-1].text
    capabilities: list[Any] = [_TurnPolicy(turn), RetryOnModelErrors(max_attempts=3)]
    if allow_local_tools or turn.pins:
        skills = Skills("/skills", include=None if allow_local_tools else turn.pins)
        await turn.load_skills(skills, workspace)
        if allow_local_tools:
            capabilities.extend([skills, FileSystem(), Planning()])
            if profile != "daily-news":
                capabilities.append(Memory(store=workspace.memory_store(), guidance=_MEMORY_GUIDANCE))
            if document:
                capabilities.append(_documents(document, workspace, context, config, reporter))
    if native_search and turn.native and (names := sorted(set(turn.tools) - {"skip_reply"})):
        capabilities.append(ToolSearch(tools=names))
    toolsets = []
    if allow_local_tools and mcp_loader:
        toolsets = await mcp_loader({
            *turn.registry, *_READ_TOOLS, "write_file", "edit_file", "file_info", "create_directory",
            "load_capability", "delegate_task", "skip_reply", "search_tools", "execute",
            "read_memory", "write_memory", "delete_memory", "search_memory", "write_plan", "read_plan",
            "add_task", "remove_task", "update_task_status", "update_task_statuses",
        })
    agent = Agent(
        _provider(turn), instructions=system_prompt, deps_type=FrontierRuntimeContext,
        tools=[native_tool(t, turn) for t in turn.registry.values()], toolsets=toolsets, capabilities=capabilities,
    )
    await emit_progress(reporter, ProgressEvent("thinking", "正在思考…"))
    try:
        await agent.run(
            turn.user_prompt, deps=context, workspace=workspace, usage_limits=UsageLimits(
                request_limit=EnvConfig.AGENT_MODEL_CALL_LIMIT, tool_calls_limit=EnvConfig.AGENT_TOOL_CALL_LIMIT,
            ),
        )
    except EndTurn:
        pass
    except ModelAPIError as exc:
        raise _provider_error(exc) from None
    except UsageLimitExceeded as exc:
        raise AgentBudgetExceeded from exc
    return turn.state
