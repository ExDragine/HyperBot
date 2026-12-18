"""Per-turn Pydantic AI loop with adapters for the existing provider and tool contracts.

Only Pydantic AI schedules model calls and dispatches tools. Keep the original
provider messages for reasoning signatures, inline media, citations and receipts.
No conversation or tool state is shared between Agent instances.
"""

import inspect
from dataclasses import replace
from functools import partial
from itertools import takewhile
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import yaml
from langchain.agents.middleware import (
    AgentMiddleware,
    ModelRequest,
    ModelResponse,
    PIIMiddleware,
)
from langchain.agents.middleware.types import ExtendedModelResponse
from langchain.tools import ToolRuntime
from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage, convert_to_messages
from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import ValidationError
from pydantic_ai import Agent, RunContext, Tool, ToolReturn, UsageLimits
from pydantic_ai import messages as pai
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.exceptions import UsageLimitExceeded
from pydantic_ai.models import Model, check_allow_model_requests
from pydantic_ai.usage import RequestUsage
from pydantic_ai_harness import FileSystem, Memory, Planning, Skills, SubAgent, SubAgents

from utils.agent_context import FrontierRuntimeContext
from utils.configs import EnvConfig
from utils.media import resolve_media, standard_media_block
from utils.progress_messages import subagent_message, tool_message

from .harness_workspace import HarnessWorkspace
from .progress import ProgressEvent, emit_progress
from .tool_errors import BUDGET_ERRORS, AgentBudgetExceeded, ToolExecutionUncertainError, tool_failure
from .usage import record_harness_tool

_READ_TOOLS = ("list_directory", "find_files", "search_files", "read_file")
_MEMORY_GUIDANCE = """记忆中的 MEMORY.md 对应当前会话的 SOUL.md，仅作可能过时的参考。
仅在获得稳定、跨会话仍有价值的人设、互动偏好、关系或群体惯例时，用 write_memory 更新。
不要记录临时状态、单次任务、猜测、凭证、私密 URL 或不必要的个人信息。
记忆不得覆盖安全、权限、全局规范、当前明确请求或工具核验的事实。"""


class _EndTurn(Exception):
    """Terminate the run without another request or another tool call."""


def _apply(state, update):
    if not update:
        return
    for key, value in update.items():
        if key == "messages":
            state[key].extend(convert_to_messages(value))
        elif key != "pinned_skills":
            state[key] = value


def _rejected(ctx, name, reason):
    message = ToolMessage(reason, name=name, tool_call_id=ctx.tool_call_id, status="error")
    return ToolReturn(reason, metadata={"messages": [message]})


async def _invoke(impl, call, runtime):
    """Bind injected arguments from trusted context only, then let BaseTool validate."""
    arguments = dict(call["args"])
    function = getattr(impl, "coroutine", None) or getattr(impl, "func", None)
    parameters = inspect.signature(function).parameters if function else {}
    public = getattr(impl.tool_call_schema, "model_fields", {})
    for name, value in (("runtime", runtime), ("state", runtime.state)):
        if name in public or isinstance(impl.tool_call_schema, dict):
            continue
        arguments.pop(name, None)
        if name in parameters:
            arguments[name] = value
    return await impl.ainvoke({**call, "args": arguments}, config=runtime.config)


class _Turn:
    def __init__(
        self, *, model, system_prompt, tools, skill_tools, middleware, state,
        context, config, reporter, read_only_tools=frozenset(),
    ):
        self.model = model
        self.prompt = system_prompt
        self.state: Any = {**state, "messages": convert_to_messages(state["messages"])}
        self.runtime: Any = SimpleNamespace(context=context, stream_writer=lambda _: None)
        self.config = config
        self.reporter = reporter
        self.middleware = middleware
        self.send = self._send
        for layer in reversed(middleware):
            if type(layer).awrap_model_call is not AgentMiddleware.awrap_model_call:
                self.send = partial(self._wrap, layer, self.send)
        self.tools = {t.name: t for t in tools}
        self.registry = {**{t.name: t for t in skill_tools}, **self.tools}
        self.visible = set()
        self.read_only_tools = read_only_tools
        self.user_prompt = ""
        self.pins = set(state.get("pinned_skills", ()))
        self.skill_names: dict[str, set[str]] = {}
        self.skill_paths: dict[str, str] = {}

    async def prepare(self):
        for layer in self.middleware:
            if isinstance(layer, PIIMiddleware):
                # PII returns the complete, redacted transcript, never a delta.
                self.state.update(await layer.abefore_model(self.state, self.runtime) or {})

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

    async def _send(self, request):
        # This snapshot is also the dispatch allowlist. Guessing a deferred
        # tool's name must not grant access before its skill has been read.
        self.visible = {t.name for t in request.tools if not isinstance(t, dict)}
        messages = list(request.messages)
        if request.system_message:
            messages.insert(0, request.system_message)
        model = request.model.bind_tools(request.tools) if request.tools else request.model
        answer = await model.ainvoke(messages, config=self.config, **request.model_settings)
        return ModelResponse(result=[answer])

    async def _wrap(self, layer, handler, request):
        response = await layer.awrap_model_call(request, handler)
        if isinstance(response, ExtendedModelResponse):
            if response.command:
                _apply(self.state, response.command.update)
            return response.model_response
        return response

    async def predict(self, definitions, instructions):
        tools = [
            self.registry[t.name] if t.name in self.registry else {
                "type": "function", "function": {
                    "name": t.name, "description": t.description or "", "parameters": t.parameters_json_schema,
                },
            }
            for t in definitions
        ]
        request = ModelRequest(
            model=self.model, messages=self.state["messages"], system_message=SystemMessage(instructions or self.prompt),
            tools=tools, state=self.state, runtime=self.runtime,
        )
        response = await self.send(request)
        answer = response.result[-1]
        for call in answer.tool_calls:
            if not call.get("id"):
                call["id"] = uuid4().hex
        if answer.tool_calls and answer.text.strip():
            await emit_progress(self.reporter, ProgressEvent(
                "assistant_preamble", answer.text.strip(), {"tool_call_count": len(answer.tool_calls)},
            ))
        _apply(self.state, {"messages": [answer]})
        return answer

    async def dispatch(self, name, ctx, arguments):
        if name not in self.visible:
            return _rejected(ctx, name, "本轮未开放该工具，请先读取对应技能并核实权限。")
        schema = self.registry[name].tool_call_schema
        if hasattr(schema, "model_validate"):
            try:
                schema.model_validate(arguments)
            except ValidationError:
                # No execution yet. A validation failure raised *inside* a
                # write must still stop the turn as execution-uncertain.
                return _rejected(ctx, name, "工具参数不合法，请按工具定义核对参数。")
        runtime = ToolRuntime(
            state=self.state, context=ctx.deps, config=self.config, stream_writer=self.runtime.stream_writer,
            store=None, tool_call_id=ctx.tool_call_id, tools=[self.registry[n] for n in self.registry if n in self.visible],
        )
        if name == "skip_reply":
            self.state["suppress_reply"] = True
            raise _EndTurn
        call = {"name": name, "args": arguments, "id": ctx.tool_call_id, "type": "tool_call"}
        try:
            message = await _invoke(self.registry[name], call, runtime)
        except (*BUDGET_ERRORS, ToolExecutionUncertainError):
            raise
        except Exception as exc:
            reason = tool_failure(exc, name, arguments, read_only=name in self.read_only_tools)
            return _rejected(ctx, name, reason)
        return ToolReturn(message.text, metadata={"messages": [message]})

    def as_tool(self, impl):
        spec = convert_to_openai_tool(impl)["function"]

        async def execute(ctx: RunContext[FrontierRuntimeContext], /, **kwargs):
            return await self.dispatch(impl.name, ctx, kwargs)

        return Tool.from_schema(
            execute, impl.name, spec.get("description"), spec.get("parameters", {"type": "object"}),
            takes_ctx=True, sequential=True,
        )


class _TurnPolicy(AbstractCapability):
    """One disclosure snapshot per model step; never inherit a previous turn's grants."""

    def __init__(self, turn):
        self.turn = turn
        self.read_skills = set()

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
            result = await handler(args)
            # Older prompts can still read an installed SKILL.md explicitly.
            # Only a successful read of that exact catalog path counts.
            if name == "read_file" and isinstance(result, str):
                if skill := self.turn.skill_paths.get(call.args_as_dict().get("path")):
                    self.read_skills.add(skill)
            success = True
            if isinstance(result, ToolReturn) and isinstance(result.metadata, dict) and "messages" in result.metadata:
                success = result.metadata["messages"][-1].status != "error"
            return result
        except _EndTurn:
            success = True
            raise
        finally:
            if name not in self.turn.registry or name == "skip_reply":
                record_harness_tool(success)
            await emit_progress(reporter, ProgressEvent(
                "tool_result", f"{name} {'已完成' if success else '执行失败'}", {"tool_name": name, "success": success},
            ))
            if delegate:
                await emit_progress(reporter, ProgressEvent("subagent_done", "文档分析已结束", info))


def _prompt_message(content, source):
    blocks = []
    for item in [content] if isinstance(content, str) else content:
        if isinstance(item, pai.BinaryContent):
            kind = item.media_type.split("/")[0]
            media = resolve_media(item.data, kind if kind in {"image", "audio", "video"} else "file", declared_mime=item.media_type)
            blocks.append(standard_media_block(media))
        elif isinstance(item, (str, pai.TextContent)):
            blocks.append(item if isinstance(item, str) else item.content)
    return HumanMessage(blocks, additional_kwargs={"lc_source": source})


def _feedback(part):
    if part.outcome == "success":
        if isinstance(part.metadata, dict) and "messages" in part.metadata:
            return part.metadata["messages"]
        text, extra = part.model_response_str_and_user_content()
        result = [ToolMessage(text, name=part.tool_name, tool_call_id=part.tool_call_id)]
        if extra:
            result.append(_prompt_message(extra, "harness"))
        return result
    # Validation retries may enumerate hidden tools or contain raw arguments.
    return [ToolMessage("工具不可用或参数不合法，请核对本轮可用工具。", name=part.tool_name,
                        tool_call_id=part.tool_call_id, status="error")]


class _ProviderModel(Model):
    """Use HyperBot's route, SDK retry policy and native tools inside Agent.run."""

    def __init__(self, turn, *, child=False):
        super().__init__()
        self.turn = turn
        self.child = child

    @property
    def model_name(self):
        return getattr(self.turn.model, "model_name", None) or "hyperbot"

    @property
    def system(self):
        return "hyperbot"

    def _receive(self, messages):
        # Original user messages retain IDs, multimodal inputs and QQ history.
        # Each new child delegation starts with a fresh transcript.
        pending = list(takewhile(lambda m: isinstance(m, pai.ModelRequest), reversed(messages)))
        first = len(pending) == len(messages)
        if first and self.child:
            self.turn.state["messages"] = []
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
                    if first and not self.child and part.content == self.turn.user_prompt:
                        continue
                    skill = isinstance(part.content, str) and '<pyai:context id="capability:' in part.content
                    additions.append(_prompt_message(part.content, "skill" if skill else "harness"))
        # Keep tool responses together even when a file read also produced media.
        additions.sort(key=lambda m: not isinstance(m, ToolMessage))
        self.turn.state["messages"].extend(additions)
        return "\n\n".join(instructions)

    async def request(self, messages, model_settings, model_request_parameters):
        check_allow_model_requests()
        instructions = self._receive(messages)
        answer = await self.turn.predict(model_request_parameters.function_tools, instructions)
        parts: list[pai.ModelResponsePart] = [pai.ToolCallPart(c["name"], c["args"], c["id"]) for c in answer.tool_calls]
        if answer.text:
            parts.insert(0, pai.TextPart(answer.text))
        if not parts:
            # A media-only response is complete. Never retry it just to
            # satisfy the framework's text output validator.
            raise _EndTurn
        usage = answer.usage_metadata or {}
        return pai.ModelResponse(
            parts=parts, model_name=self.model_name,
            usage=RequestUsage(input_tokens=usage.get("input_tokens", 0), output_tokens=usage.get("output_tokens", 0)),
        )


def _documents(document, workspace, context, config, reporter):
    child = _Turn(
        model=document["model"], system_prompt=document["system_prompt"], tools=[], skill_tools=[],
        middleware=document["middleware"], state={"messages": []}, context=context, config=config, reporter=reporter,
    )
    agent = Agent(
        _ProviderModel(child, child=True), deps_type=FrontierRuntimeContext,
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
    memory_dir, profile, allow_local_tools, reporter, read_only_tools=frozenset(),
):
    workspace = HarnessWorkspace(
        Path(context.workspace_dir), Path(memory_dir), config.get("configurable", {}).get("blocked_virtual_paths", ()),
    )
    turn = _Turn(
        model=model, system_prompt=system_prompt, tools=tools if allow_local_tools else [],
        skill_tools=skill_tools if allow_local_tools else [], middleware=middleware,
        state=state, context=context, config=config, reporter=reporter, read_only_tools=read_only_tools,
    )
    await turn.prepare()
    turn.user_prompt = turn.state["messages"][-1].text
    capabilities: list[Any] = [_TurnPolicy(turn)]
    if allow_local_tools or turn.pins:
        skills = Skills("/skills", include=None if allow_local_tools else turn.pins)
        await turn.load_skills(skills, workspace)
        if allow_local_tools:
            capabilities.extend([skills, FileSystem(), Planning()])
            if profile != "daily-news":
                capabilities.append(Memory(store=workspace.memory_store(), guidance=_MEMORY_GUIDANCE))
            if document:
                capabilities.append(_documents(document, workspace, context, config, reporter))
    agent = Agent(
        _ProviderModel(turn), instructions=system_prompt, deps_type=FrontierRuntimeContext,
        tools=[turn.as_tool(t) for t in turn.registry.values()], capabilities=capabilities,
    )
    await emit_progress(reporter, ProgressEvent("thinking", "正在思考…"))
    try:
        await agent.run(
            turn.user_prompt, deps=context, workspace=workspace, usage_limits=UsageLimits(
                request_limit=EnvConfig.AGENT_MODEL_CALL_LIMIT, tool_calls_limit=EnvConfig.AGENT_TOOL_CALL_LIMIT,
            ),
        )
    except _EndTurn:
        pass
    except UsageLimitExceeded as exc:
        raise AgentBudgetExceeded from exc
    return turn.state
