"""Per-turn Pydantic AI loop with adapters for the existing provider and tool contracts.

Only Pydantic AI schedules model calls and dispatches tools. Keep the original
provider messages for reasoning signatures, inline media, citations and receipts.
No conversation or tool state is shared between Agent instances.
"""

from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from itertools import takewhile
from typing import Any
from uuid import uuid4

from pydantic_ai import Agent, DeferredToolRequests, UsageLimits
from pydantic_ai import messages as pai
from pydantic_ai.capabilities import CapabilityOrdering, RetryOnModelErrors, ToolSearch, on_event
from pydantic_ai.exceptions import (
    ModelAPIError,
    OutputRetriesExceeded,
    OutputTokenLimitExceeded,
    UsageLimitExceeded,
)
from pydantic_ai.models import CompletedStreamedResponse, check_allow_model_requests
from pydantic_ai.usage import RunUsage
from pydantic_ai_harness import FileSystem, SubAgent, SubAgents, wrapped_up_by
from pydantic_ai_harness.file_system import DEFAULT_TOOL_NAMES, READ_ONLY_TOOL_NAMES
from pydantic_ai_harness.spend_limits import SpendLimitExceeded, SpendRecordedEvent
from pydantic_ai_harness.tool_output_limits import (
    GREP_TOOL_NAME,
    GREP_TOOL_RESULT_KIND,
    READ_TOOL_NAME,
    READ_TOOL_RESULT_KIND,
)

from core.concurrency import remaining_agent_time
from core.contracts.agent_context import AgentContext
from core.contracts.tools import REVIEWED_TOOLS
from core.contracts.transcript import TurnMessage
from core.decision.structured_llm import structured_output
from core.infrastructure.configs import current_config
from core.providers.llm_factory import structured_output_options
from core.providers.web_search import HostedTools
from core.runtime.harness_profiles import repetition_guard
from core.runtime.progress_messages import subagent_message, tool_message

from .context_tokens import native_inputs
from .entry_policy import API_KEY_PATTERN, EntryPolicy
from .harness_controls import FINAL_ANSWER, VerifyWorkspace, execution_controls, monitoring, stale_files
from .harness_skills import project_skill_reads
from .media_inputs import MediaInputs
from .progress import ProgressEvent, emit_progress
from .pydantic_messages import (
    TOOL_ERROR,
    _feedback,
    _parameters,
    _project,
    input_messages,
    prepare_inputs,
)
from .pydantic_tools import (
    EndTurn,
    LocalFunctionToolset,
    LocalToolPolicy,
    charge_tool_attempt,
    read_failure_reporter,
    reject_tool,
    tool_succeeded,
)
from .session_context import qq_history, split_history
from .tool_errors import AgentBudgetExceeded
from .usage import MeteredModel, ModelAttempts, record_harness_tool

_READ_TOOLS = tuple(name for name in DEFAULT_TOOL_NAMES if name in READ_ONLY_TOOL_NAMES and name != "file_info")
_HARNESS_NAMES = {
    READ_TOOL_NAME, GREP_TOOL_NAME,
    "search_work_log", "read_work_log", "ask_user_question",
    "write_plan", "add_task", "remove_task", "update_task_status", "update_task_statuses",
    "add_subtask", "set_dependency", "read_plan", "get_available_tasks",
    # Keep retired delegation names reserved against MCP collisions.
    "list_tasks", "check_task", "answer_task", "message_task", "cancel_task",
}


def _redact_item(item):
    if isinstance(item, str):
        return API_KEY_PATTERN.sub("[API key]", item)
    if isinstance(item, pai.TextContent) and API_KEY_PATTERN.search(item.content):
        # StructuredContent.value could otherwise send the original value to a structured provider.
        return pai.TextContent(API_KEY_PATTERN.sub("[API key]", item.content))
    if isinstance(item, dict) and isinstance(item.get("text"), str) and API_KEY_PATTERN.search(item["text"]):
        return {**item, "text": API_KEY_PATTERN.sub("[API key]", item["text"])}
    return item


def _redact_content(content):
    if isinstance(content, str):
        return _redact_item(content)
    items = [_redact_item(item) for item in content]
    return content if all(a is b for a, b in zip(items, content, strict=True)) else items


def _redact(message):
    if message.role == "user":
        return message.model_copy(update={"content": _redact_content(message.content)})
    return message


@dataclass(frozen=True)
class _AttemptOptions:
    """Only instructions and tool disclosure depend on the hosted-tool policy."""

    system_message: TurnMessage
    tools: list
    context: AgentContext
    wrapped_up: bool = False

    def override(self, **changes):
        return replace(self, **changes)


def _safe_feedback(part: pai.RetryFeedbackPart):
    # Filter before Model.prepare_messages turns feedback into a user or
    # system prompt. Validation details can quote private argument values.
    if isinstance(part.source, pai.OperatorSource) or part.content == VerifyWorkspace.retry_hint:
        return part
    return replace(part, content="上次回复未通过校验，请根据当前请求和工具结果重新作答。")


def _refused(part):
    return isinstance(part.metadata, dict) and (
        "prompt_injection" in part.metadata or "tool_call_judge" in part.metadata
        or part.metadata.get("origin") == "pydantic-ai-harness.tool_budgets.refusal.v1"
    )


def _safe_part(part, hints):
    if isinstance(part, pai.RetryFeedbackPart):
        return _safe_feedback(part)
    if isinstance(part, pai.ToolReturnPart):
        if part.outcome != "success":
            hint = hints.get((part.tool_name, part.tool_call_id))
            text = hint if hint and hint == part.content else TOOL_ERROR
            return replace(part, content=text, metadata=None)
        if _refused(part):
            return replace(part, outcome="failed", metadata=None)
        # Never rebuild a result from LocalResult: the SDK may already have trimmed its content.
        if part.metadata is not None:
            return replace(part, metadata=None)
    if isinstance(part, pai.UserPromptPart):
        content = _redact_content(part.content)
        if content is not part.content:
            return replace(part, content=content)
    return part


def _prepare_for_sdk(message, skill_bodies):
    if not isinstance(message, pai.ModelRequest):
        return message
    message = project_skill_reads(message, skill_bodies)
    if not any(isinstance(part, pai.RetryFeedbackPart) for part in message.parts):
        return message
    return replace(message, parts=[
        _safe_feedback(part) if isinstance(part, pai.RetryFeedbackPart) else part for part in message.parts
    ])


def _provider_view(message, hints):
    if not isinstance(message, pai.ModelRequest):
        return message
    parts = [_safe_part(part, hints) for part in message.parts]
    if all(a is b for a, b in zip(parts, message.parts, strict=True)):
        return message
    return replace(message, parts=parts)


class _Turn:
    def __init__(
        self, *, model, system_prompt, tools, skill_tools, middleware, state,
        context, reporter, read_only_tools=frozenset(),
    ):
        self.model = model
        self.attempts = ModelAttempts()
        self.component = "main"
        self.attempt: _AttemptOptions | None = None
        self.entry: EntryPolicy | None = None
        self.history = None
        self.failure_hints = {}
        self.inputs: list[pai.ModelMessage] = []
        self.prompt = system_prompt
        self.state: Any = {**state, "messages": [TurnMessage.from_input(item) for item in state["messages"]]}
        self.context = context
        self.config = current_config()
        self.reporter = reporter
        self.media = [item for item in middleware if isinstance(item, MediaInputs)]
        self.hosted = [item for item in middleware if isinstance(item, HostedTools)]
        self.tools = {t.name: t for t in tools}
        self.registry = {**{t.name: t for t in skill_tools}, **self.tools}
        self.visible = set()
        self.local_enabled = True
        self.recovering = False
        self.final_request = False
        self.read_only_tools = read_only_tools
        self.user_prompt = ""
        self.pins = set(state.get("pinned_skills", ()))
        self.skill_bodies: dict[str, str] = {}

    def _tool_feedback(self, part):
        feedback = _feedback(part)
        if part.outcome in {"failed", "retried"}:
            # Never relay arbitrary exception or MCP text, even with a reused call ID.
            hint = self.failure_hints.get((part.tool_name, part.tool_call_id), None)
            if hint and hint == part.content:
                feedback[0] = feedback[0].model_copy(update={"content": hint})
            return feedback
        if _refused(part):
            feedback[0] = feedback[0].model_copy(update={"status": "error"})
        return feedback

    def _pending_requests(self, messages):
        if self.history:
            _, messages = split_history(messages)
        pending = takewhile(lambda m: isinstance(m, pai.ModelRequest), reversed(messages))
        return list(pending)[::-1]

    def receive(self, messages):
        """Publish new tool receipts exactly once, before per-attempt hooks and retries."""
        for request in self._pending_requests(messages):
            for part in request.parts:
                if isinstance(part, pai.ToolReturnPart):
                    self.state["messages"].extend(self._tool_feedback(part))

    def closing(self, settings, request: _AttemptOptions):
        return request.wrapped_up or self.recovering or self.attempts.last or (settings or {}).get("tool_choice") == "none"

    def prepare_attempt(self, ctx, request_context):
        # Harness renders the selected model's instructions after before_model_request.
        pending = self._pending_requests(request_context.messages)
        instructions = []
        for message in pending:
            if message.instructions:
                instructions.append(message.instructions)
            instructions.extend(p.content for p in message.parts if isinstance(p, pai.SystemPromptPart))
        prefix = "\n".join(instructions) or self.prompt
        params = request_context.model_request_parameters
        # The SDK retains withdrawn tool definitions for prompt caching. A new
        # QQ turn must not advertise them until their capability is loaded again.
        tools = [
            t for t in params.function_tools
            if t.name not in self.registry or t.capability_id is None or ctx.is_tool_available(t)
        ]
        request = _AttemptOptions(
            TurnMessage(role="system", content=prefix), tools, self.context, wrapped_up_by(pending) is not None,
        )
        if self.closing(request_context.model_settings, request):
            # Avoid advertising hosted tools or reserving their quota for a text-only answer.
            request = request.override(tools=[])
        else:
            for policy in self.hosted:
                request = policy.prepare_request(request)
        self.visible = {t.name for t in request.tools if not isinstance(t, dict)}
        self.attempt = request
        params = _parameters(params, request.tools)
        # Keep cache boundaries supplied by Harness. This hint only belongs
        # to this attempt and must not become part of persistent history.
        hint = request.system_message.text.removeprefix(prefix).strip()
        if hint and params.instruction_parts is not None:
            parts = [*params.instruction_parts, pai.InstructionPart(content=hint, dynamic=True)]
            params = replace(params, instruction_parts=parts)
        return replace(request_context, model_request_parameters=params)

    def bounded_input(self, messages, *, final=False):
        """Apply QQ limits to the SDK window after compaction, including overflow retries."""
        if self.attempt is None:
            raise RuntimeError("Model request was not prepared")
        request = self.attempt
        if final and not request.wrapped_up:
            request = request.override(
                tools=[], system_message=TurnMessage(role="system", content=request.system_message.text + "\n\n" + FINAL_ANSWER),
            )
        # A suspended continuation can bypass Model.prepare_messages. Filter the actual
        # prompts and tool returns here, including user-channel data rendered by the SDK.
        outgoing = [_provider_view(m, self.failure_hints) for m in pai.post_compaction_window(messages)]
        for policy in self.media:
            outgoing = policy.prepare_messages(outgoing)
        prior, live = split_history(outgoing) if self.history else ([], outgoing)
        inputs = list(native_inputs(live))
        if prior and self.history:
            outgoing, history = self.history.prepare(outgoing, prior, [request.system_message, *inputs], request.tools)
            inputs = [*history, *inputs]

        # A suspended response must remain last. Keep request boundaries and SDK metadata.
        for index in reversed(range(len(outgoing))):
            message = outgoing[index]
            if isinstance(message, pai.ModelRequest):
                if message.instructions != request.system_message.text:
                    outgoing[index] = replace(message, instructions=request.system_message.text)
                break
        return request, outgoing, [request.system_message, *inputs]

    async def record(self, answer):
        for call in answer.tool_calls:
            if not call.get("id"):
                call["id"] = uuid4().hex
        if answer.tool_calls and answer.text.strip():
            await emit_progress(self.reporter, ProgressEvent(
                "assistant_preamble", answer.text.strip(), {"tool_call_count": len(answer.tool_calls)},
            ))
        self.state["messages"].append(answer)


class _TurnPolicy(LocalToolPolicy[_Turn]):
    """One disclosure snapshot per model step; never inherit a previous turn's grants."""

    @on_event(SpendRecordedEvent)
    async def record_quota_warning(self, ctx, event):
        if self.turn.entry is not None:
            self.turn.entry.record_spend(event.budgets)

    def get_ordering(self) -> CapabilityOrdering:
        # Drop a rejected search extension before retrying a transient model error.
        return CapabilityOrdering(position="innermost", wrapped_by=(RetryOnModelErrors,))

    def get_wrapper_model(self, model):
        # SDK redirects may select a different model on every attempt.
        return _NativeProvider(model, self.turn)

    async def before_model_request(self, ctx, request_context):
        self.turn.attempts.step = ctx.run_step
        self.turn.receive(request_context.messages)
        if self.turn.entry is not None and self.turn.entry.private:
            # The SDK owns the request deadline, including backoff and paused responses.
            settings = dict(request_context.model_settings or {})
            timeout = self.turn.config.AGENT_LLM_TIMEOUT_SECONDS
            existing = settings.get("request_timeout", (request_context.model.settings or {}).get("request_timeout"))
            settings["request_timeout"] = min(timeout, existing) if existing is not None else timeout
            return replace(request_context, model_settings=settings)
        return request_context

    async def prepare_model_request(self, ctx, request_context):
        self.turn.attempts.check()
        return self.turn.prepare_attempt(ctx, request_context)

    async def on_model_request_error(self, ctx, *, request_context, error):
        if isinstance(error, ModelAPIError):
            for policy in self.turn.hosted:
                policy.on_model_error(error)
        raise error

    async def after_model_request(self, ctx, *, request_context, response):
        # Core has recorded the billed response for SpendLimits. Reject a provider
        # that ignored the final tool ban before projecting it or dispatching calls.
        if self.turn.final_request and any(
            isinstance(p, (pai.ToolCallPart, pai.NativeToolCallPart, pai.NativeToolReturnPart))
            for p in response.parts
        ):
            raise UsageLimitExceeded("Tool call after final answer boundary")
        answer = _project(response, request_context.model.system)
        for policy in self.turn.hosted:
            policy.on_model_response(answer)
        await self.turn.record(answer)
        if not answer.text and not answer.tool_calls:
            raise EndTurn
        return response

    async def prepare_tools(self, ctx, tool_defs):
        if not self.turn.local_enabled:
            return []
        # ToolOutputLimits uses Truncate exclusively. No spill handles exist to query.
        return [
            replace(t, sequential=True) for t in tool_defs
            if t.tool_kind not in (READ_TOOL_RESULT_KIND.id, GREP_TOOL_RESULT_KIND.id)
        ]

    async def wrap_tool_execute(self, ctx, *, call, tool_def, args, handler):
        name = call.tool_name
        reporter = self.turn.reporter
        await emit_progress(reporter, ProgressEvent("tool_call", tool_message(name), {"tool_name": name}))
        success = False
        try:
            if name in self.turn.registry and name not in self.turn.visible:
                ctx.usage.incr(RunUsage(tool_calls=1))
                return reject_tool(self.turn, ctx, name, "本轮未开放该工具，请先加载对应技能并核实权限。")
            if self.turn.entry is not None and name in self.turn.registry:
                if denial := self.turn.entry.call_denial(self.turn.registry[name], call, args):
                    ctx.usage.incr(RunUsage(tool_calls=1))
                    return reject_tool(self.turn, ctx, name, denial)
            result = await charge_tool_attempt(ctx, handler, args)
            success = tool_succeeded(result)
            return result
        except EndTurn:
            success = True
            raise
        finally:
            await self._report_tool(call, success)

    async def _report_tool(self, call, success):
        name = call.tool_name
        status = "已完成" if success else "执行失败"
        record_harness_tool(success)
        details = {"tool_name": name, "success": success}
        await emit_progress(self.turn.reporter, ProgressEvent("tool_result", f"{name} {status}", details))


class _NativeProvider(MeteredModel):
    """Keep native model profiles, settings and tool search visible to Agent.run."""

    def __init__(self, model, turn):
        super().__init__(model, turn.component, turn.attempts)
        self.turn = turn

    def prepare_messages(self, messages, model_request_parameters=None):
        # Work on this provider's view only. The SDK needs its instruction
        # deltas intact to restore loaded skills across compaction.
        messages = prepare_inputs(messages, self.turn.inputs)
        projected = [_prepare_for_sdk(m, self.turn.skill_bodies) for m in messages]
        return super().prepare_messages(projected, model_request_parameters)

    @asynccontextmanager
    async def request_stream(self, messages, model_settings, model_request_parameters, run_context=None):
        # SubAgents consumes events. Route it through the same budget and transcript adapter.
        response = await self.request(messages, model_settings, model_request_parameters)
        # Buffered replay skips Pydantic AI's stream parser. Typed calls are required
        # to pair a successful load_capability return with its skill in history.
        definitions = model_request_parameters.tool_defs
        parts = []
        for part in response.parts:
            if isinstance(part, pai.ToolCallPart) and (definition := definitions.get(part.tool_name)):
                if part.ui_visibility is None and definition.ui_visibility is not None:
                    part = replace(part, ui_visibility=definition.ui_visibility)
                if part.tool_kind is None and definition.tool_kind is not None:
                    part = pai.ToolCallPart.narrow_type(part, tool_kind=definition.tool_kind)
            parts.append(part)
        yield CompletedStreamedResponse(
            replace(response, parts=parts), model_request_parameters=model_request_parameters, replay_events=True,
        )

    async def request(self, messages, model_settings, model_request_parameters):
        check_allow_model_requests()
        # WrapUpAtLimits sets tool_choice on the final logical request. Some
        # providers ignore it and overflow retries can bypass preparation, so
        # enforce both ceilings here, immediately before every actual dispatch.
        attempt = self.turn.attempt
        if attempt is None:
            raise RuntimeError("Model request was not prepared")
        final = self.turn.closing(model_settings, attempt)
        if final:
            params = model_request_parameters
            parts = params.instruction_parts
            # WrapUpAtLimits already enqueued its request-scoped instruction. Only
            # recovery and an earlier physical ceiling need a host-supplied hint.
            if parts is not None and not attempt.wrapped_up:
                parts = [*parts, pai.InstructionPart(content=FINAL_ANSWER, dynamic=True)]
            model_request_parameters = replace(params, function_tools=[], native_tools=[], instruction_parts=parts)
        request, history, inputs = self.turn.bounded_input(messages, final=final)
        # start() consumes a slot, so closing() would describe the next attempt.
        self.turn.final_request = final
        return await self.send(history, model_settings, model_request_parameters, inputs, request.tools)


class _MemberAgent(Agent[AgentContext, str]):
    """Keep each foreground document analysis isolated from the main turn."""

    def __init__(self, *, name, model, prompt, context, reporter, middleware=()):
        super().__init__(model, name=name, instructions=prompt, deps_type=AgentContext)
        self.child_options = {
            "model": model, "system_prompt": prompt, "middleware": middleware, "context": context, "reporter": reporter,
        }

    async def run(self, *args, **kwargs):
        child = _Turn(**self.child_options, state={"messages": []}, tools=[], skill_tools=[])
        if limits := kwargs.get("usage_limits"):
            child.attempts.limit = limits.request_limit
        child.component = "document"
        window = getattr(child.model, "context_window", None)
        kwargs["capabilities"] = [
            *(kwargs.get("capabilities") or ()), FileSystem(read_only=True, tools=_READ_TOOLS), stale_files(),
            RetryOnModelErrors(max_attempts=3), _TurnPolicy(child), repetition_guard(_READ_TOOLS),
            *monitoring(window, model_name=child.model.model_name),
            *execution_controls(window), read_failure_reporter(child),
        ]
        name = self.name or "子代理"
        info = {"name": name}
        await emit_progress(child.reporter, ProgressEvent("subagent_start", subagent_message(name), info))
        try:
            return await super().run(*args, **kwargs)
        finally:
            await emit_progress(child.reporter, ProgressEvent("subagent_done", "子任务已结束", info))


def _members(document, workspace, context, reporter):
    agent = _MemberAgent(
        name=document["name"], model=document["model"], prompt=document["system_prompt"],
        context=context, reporter=reporter, middleware=document["middleware"],
    )
    return SubAgents(
        agents=[SubAgent(
            agent, name=document["name"], description=document["description"], read_only=True,
            usage_limits=UsageLimits(request_limit=6, tool_calls_limit=8),
            can_ask_questions=False, resumable=False,
        )],
        inherit_tools=False,
        forward_usage=False, contain_errors=True, max_depth=2, workspace=workspace,
    )


def _prepare_context(turn, context, session_window):
    turn.state["messages"] = [_redact(item) for item in turn.state["messages"]]
    if session_window is not None:
        *prior, current = turn.state["messages"]
        turn.state["messages"] = [current]
        turn.history = qq_history(prior, context, session_window, turn.config.ADVAN_MODEL)
    turn.user_prompt = turn.state["messages"][-1].text


async def run_pydantic(
    *, model, system_prompt, tools, skill_tools, middleware, state, context, document,
    memory_dir, profile, allow_local_tools, reporter, read_only_tools=frozenset(), mcp_loader=None, native_search=False,
    session_window=None, prepared_entry=None, qq_task=None, output_schema=None,
):
    if output_schema is not None and (profile != "daily-news" or allow_local_tools or qq_task is not None):
        raise ValueError("Structured drafts require the restricted daily-news entry point")
    read_only_tools = frozenset(read_only_tools) - REVIEWED_TOOLS
    entry = EntryPolicy.recheck(profile, context, prepared_entry)
    tools, skill_tools, document, mcp_loader = entry.select_tools(
        context, tools, skill_tools, document, mcp_loader, read_only_tools,
    )
    notice = None
    if prepared_entry is None and qq_task is None:
        qq_task, notice = await entry.prepare_task(context.conversation, allow_local_tools)
    recovering = qq_task is not None and qq_task.recovery
    if recovering:
        allow_local_tools = False
        middleware = [policy for policy in middleware if not isinstance(policy, HostedTools)]
    turn = _Turn(
        model=model, system_prompt=system_prompt, tools=tools if allow_local_tools else [],
        skill_tools=skill_tools if allow_local_tools else [], middleware=middleware,
        state=state, context=context, reporter=reporter, read_only_tools=read_only_tools,
    )
    turn.entry = entry
    turn.local_enabled = allow_local_tools
    turn.recovering = recovering
    _prepare_context(turn, context, session_window)
    if notice:
        turn.state["messages"].append(TurnMessage(role="assistant", content=notice))
        return turn.state
    workspace = entry.workspace(context, memory_dir)
    window = session_window.input_window if session_window else getattr(model, "context_window", None)
    capabilities: list[Any] = [
        RetryOnModelErrors(max_attempts=3), _TurnPolicy(turn),
        repetition_guard((*read_only_tools, *_READ_TOOLS)), *monitoring(window, model_name=model.model_name),
        *execution_controls(
            window, private=entry.private,
            log=allow_local_tools and entry.foreground,
        ),
    ]
    quota = await entry.configure_budget(turn.attempts, capabilities, qq_task)
    if not recovering:
        await entry.add_capabilities(turn, workspace, capabilities, plan_store=qq_task.plan if qq_task else None)
        if allow_local_tools and document:
            capabilities.append(_members(document, workspace, context, reporter))
    toolsets = await _toolsets(turn, capabilities, native_search, mcp_loader)
    await emit_progress(reporter, ProgressEvent("thinking", "正在思考…"))
    try:
        await _drive(turn, context, workspace, toolsets, capabilities, qq_task, output_schema)
    except EndTurn:
        pass
    except UsageLimitExceeded as exc:
        if quota is not None and isinstance(exc, SpendLimitExceeded):
            await quota.check()
        raise AgentBudgetExceeded from exc
    return turn.state


async def _toolsets(turn, capabilities, native_search, mcp_loader):
    if native_search and (names := sorted(set(turn.tools) - {"skip_reply"})):
        capabilities.append(ToolSearch(tools=names))
    toolsets = [LocalFunctionToolset(turn.tools.values(), turn)] if turn.tools else []
    if turn.local_enabled and mcp_loader:
        toolsets.extend(await mcp_loader({
            *turn.registry, *DEFAULT_TOOL_NAMES, *_HARNESS_NAMES,
            "ask_parent", "load_capability", "delegate_task", "skip_reply", "search_tools", "execute",
            "read_memory", "write_memory", "delete_memory", "search_memory",
        }))
    return toolsets


def _draft_output(turn, schema):
    # Research needs the provider's native search protocol. Never add a forced
    # output tool to either of the tool-restricted daily-news phases.
    options = structured_output_options(
        turn.config.ADVAN_MODEL, turn.config.ADVAN_MODEL_PROVIDER, method="text_json" if turn.hosted else None,
    )
    if options["method"] == "function_calling" or (
        options["method"] == "json_schema" and not turn.model.profile.get("supports_json_schema_output", False)
    ):
        options = {"method": "text_json"}
    return structured_output(schema, options, optional_draft=True)


def _conversation(turn, capabilities, task):
    conversation = turn.history.conversation if turn.history else None
    if task:
        if task.conversation is not None:
            turn.history = None
        if not task.recovery:
            capabilities.extend(task.capabilities())
    return conversation


async def _drive(turn, context, workspace, toolsets, capabilities, task, output_schema=None):
    conversation = _conversation(turn, capabilities, task)
    # A resumed task already has its input. Decode fresh QQ attachments once per turn,
    # then let each provider attempt frame and budget that same original input.
    if not task or task.conversation is None:
        turn.inputs = input_messages(turn.state["messages"])
    limits = UsageLimits(
        request_limit=turn.config.AGENT_MODEL_CALL_LIMIT, tool_calls_limit=turn.config.AGENT_TOOL_CALL_LIMIT,
    )
    if turn.attempts.limit is None:
        turn.attempts.limit = turn.config.AGENT_MODEL_ATTEMPT_LIMIT or turn.config.AGENT_MODEL_CALL_LIMIT
    capabilities.append(read_failure_reporter(turn))
    output_type = [str, DeferredToolRequests] if task and not task.recovery else str
    if output_schema is not None:
        output_type, suffix = _draft_output(turn, output_schema)
        turn.prompt += suffix
    agent = Agent(
        turn.model, instructions=turn.prompt, deps_type=AgentContext,
        toolsets=toolsets, capabilities=capabilities,
        output_type=output_type, retries=0 if output_schema is not None else None,
    )
    if task:
        notice = await task.run(
            agent, turn.user_prompt, conversation, on_recovery=turn.entry.on_recovery,
            deps=context, workspace=workspace, usage_limits=limits,
        )
        if notice:
            turn.state["messages"].append(TurnMessage(role="assistant", content=notice))
        return
    try:
        result = await agent.run(
            turn.user_prompt, conversation=conversation, deps=context, workspace=workspace,
            usage_limits=limits, timeout=remaining_agent_time(),
        )
    except (OutputRetriesExceeded, OutputTokenLimitExceeded) as exc:
        if output_schema is None or (
            isinstance(exc, OutputRetriesExceeded)
            and (exc.tool_name is not None or exc.last_cause not in ("validation_error", "no_output"))
        ):
            raise
        # Preserve search evidence when a prompted or native draft is invalid.
        # Only the news service owns the remaining generation attempts.
        turn.state["structured_response"] = None
    else:
        if output_schema is not None:
            turn.state["structured_response"] = result.output
