"""Per-turn Pydantic AI loop with adapters for the existing provider and tool contracts.

Only Pydantic AI schedules model calls and dispatches tools. Keep the original
provider messages for reasoning signatures, inline media, citations and receipts.
No conversation or tool state is shared between Agent instances.
"""

import inspect
from functools import partial
from typing import Any, Literal
from uuid import uuid4

from deepagents import FilesystemMiddleware, MemoryMiddleware
from langchain.agents.middleware import (
    AgentMiddleware,
    ModelRequest,
    ModelResponse,
    PIIMiddleware,
    TodoListMiddleware,
    ToolCallRequest,
    ToolErrorMiddleware,
)
from langchain.agents.middleware.types import ExtendedModelResponse
from langchain.tools import ToolRuntime, tool
from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
from langchain_core.utils.function_calling import convert_to_openai_tool
from langgraph.graph.message import add_messages
from langgraph.runtime import Runtime
from langgraph.types import Command
from pydantic import ValidationError
from pydantic_ai import Agent, RunContext, Tool, ToolReturn, UsageLimits
from pydantic_ai import messages as pai
from pydantic_ai.exceptions import UsageLimitExceeded
from pydantic_ai.models import Model, check_allow_model_requests
from pydantic_ai.usage import RequestUsage

from utils.agent_context import FrontierRuntimeContext
from utils.configs import EnvConfig
from utils.progress_messages import subagent_message, tool_message

from .progress import ProgressEvent, emit_progress
from .skill_tools import CompactSkillsMiddleware
from .tool_errors import AgentBudgetExceeded

_READ_TOOLS = ("ls", "glob", "grep", "read_file")


class _EndTurn(Exception):
    """Terminate the run without another request or another tool call."""


def _apply(state, update):
    if not update:
        return
    for key, value in update.items():
        if key == "messages":
            state[key] = add_messages(state[key], value)
        elif key != "pinned_skills":
            state[key] = value


def _rejected(ctx, name, reason):
    message = ToolMessage(reason, name=name, tool_call_id=ctx.tool_call_id, status="error")
    return ToolReturn(reason, metadata={"messages": [message]})


async def _invoke(request):
    """Bind injected arguments from trusted context only, then let BaseTool validate."""
    impl = request.tool
    call = request.tool_call
    arguments = dict(call["args"])
    function = getattr(impl, "coroutine", None) or getattr(impl, "func", None)
    parameters = inspect.signature(function).parameters if function else {}
    public = getattr(impl.tool_call_schema, "model_fields", {})
    for name, value in (("runtime", request.runtime), ("state", request.state)):
        if name in public or isinstance(impl.tool_call_schema, dict):
            continue
        arguments.pop(name, None)
        if name in parameters:
            arguments[name] = value
    return await impl.ainvoke({**call, "args": arguments}, config=request.runtime.config)


class _Turn:
    def __init__(self, *, model, system_prompt, tools, skill_tools, middleware, state, context, config, reporter):
        self.model = model
        self.prompt = system_prompt
        self.state: Any = {**state, "messages": add_messages([], state["messages"])}
        self.runtime = Runtime(context=context)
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
        self.errors = next(m for m in middleware if isinstance(m, ToolErrorMiddleware))
        self.files = next(m for m in middleware if isinstance(m, FilesystemMiddleware))

    async def prepare(self):
        for layer in self.middleware:
            if isinstance(layer, PIIMiddleware):
                _apply(self.state, await layer.abefore_model(self.state, self.runtime))
            if isinstance(layer, (MemoryMiddleware, CompactSkillsMiddleware)):
                _apply(self.state, await layer.abefore_agent(self.state, self.runtime, self.config))
            if isinstance(layer, CompactSkillsMiddleware):
                _apply(self.state, await layer.abefore_model(self.state, self.runtime))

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

    async def predict(self, names):
        request = ModelRequest(
            model=self.model, messages=self.state["messages"], system_message=SystemMessage(self.prompt),
            tools=[t for name, t in self.tools.items() if name in names], state=self.state, runtime=self.runtime,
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
        request = ToolCallRequest(
            tool_call={"name": name, "args": arguments, "id": ctx.tool_call_id, "type": "tool_call"},
            tool=self.registry[name], state=self.state, runtime=runtime,
        )
        await emit_progress(self.reporter, ProgressEvent("tool_call", tool_message(name), {"tool_name": name}))
        success = False
        try:
            async def execute(req):
                return await self.files.awrap_tool_call(req, _invoke)

            result = await self.errors.awrap_tool_call(request, execute)
            update = result.update if isinstance(result, Command) else {"messages": [result]}
            message = next(m for m in update["messages"] if isinstance(m, ToolMessage))
            success = message.status != "error"
            if update.get("suppress_reply"):
                _apply(self.state, update)
                raise _EndTurn
            return ToolReturn(message.text, metadata=update)
        finally:
            await emit_progress(self.reporter, ProgressEvent(
                "tool_result", f"{name} {'已完成' if success else '执行失败'}", {"tool_name": name, "success": success},
            ))

    def as_tool(self, impl):
        spec = convert_to_openai_tool(impl)["function"]

        async def execute(ctx: RunContext[FrontierRuntimeContext], /, **kwargs):
            return await self.dispatch(impl.name, ctx, kwargs)

        return Tool.from_schema(
            execute, impl.name, spec.get("description"), spec.get("parameters", {"type": "object"}),
            takes_ctx=True, sequential=True,
        )

    async def run(self, limits):
        trigger_index = len(self.state["messages"]) - 1
        await self.prepare()
        user_prompt = self.state["messages"][trigger_index].text
        agent = Agent(
            _ProviderModel(self), deps_type=FrontierRuntimeContext,
            tools=[self.as_tool(t) for t in self.registry.values()],
        )
        await emit_progress(self.reporter, ProgressEvent("thinking", "正在思考…"))
        try:
            await agent.run(
                user_prompt, deps=self.runtime.context, usage_limits=limits,
            )
        except _EndTurn:
            pass
        except UsageLimitExceeded as exc:
            raise AgentBudgetExceeded from exc
        return self.state


class _ProviderModel(Model):
    """Use HyperBot's route, SDK retry policy and native tools inside Agent.run."""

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
        # Consume only the new batch. The original tool payloads stay out of
        # text serialization and preserve artifact bytes and message IDs.
        for part in messages[-1].parts:
            if isinstance(part, pai.ToolReturnPart):
                # Framework feedback for unknown tools can list hidden tools.
                # Only return our own messages or a fixed error to the provider.
                if part.metadata:
                    _apply(self.turn.state, part.metadata)
                else:
                    error = "工具不可用或参数不合法，请检查本轮可用工具。"
                    message = ToolMessage(error, name=part.tool_name, tool_call_id=part.tool_call_id, status="error")
                    _apply(self.turn.state, {"messages": [message]})
        answer = await self.turn.predict({t.name for t in model_request_parameters.function_tools})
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


def _document_tool(document, backend, permissions, context, config, reporter):
    @tool("task", description=document["description"])
    async def task(description: str, subagent_type: Literal["document-agent"]) -> str:
        files = FilesystemMiddleware(backend=backend, tools=list(_READ_TOOLS), permissions=permissions)
        child = _Turn(
            model=document["model"], system_prompt=document["system_prompt"], tools=files.tools, skill_tools=[],
            middleware=[files, *document["middleware"]], state={"messages": [HumanMessage(description)]},
            context=context, config=config, reporter=reporter,
        )
        await emit_progress(reporter, ProgressEvent("subagent_start", subagent_message(subagent_type), {"name": subagent_type}))
        try:
            result = await child.run(UsageLimits(request_limit=6, tool_calls_limit=8))
            return result["messages"][-1].text
        except AgentBudgetExceeded:
            return "文档分析达到调用上限，未完成分析。"
        finally:
            await emit_progress(reporter, ProgressEvent("subagent_done", "文档分析已结束", {"name": subagent_type}))

    return task


async def run_pydantic(
    *, model, system_prompt, tools, skill_tools, middleware, state, context, config, document,
    backend, permissions, allow_local_tools, reporter,
):
    direct = list(tools) if allow_local_tools else []
    if not allow_local_tools:
        skill_tools = []
    if allow_local_tools:
        planning = TodoListMiddleware()
        middleware = [planning, *middleware]
        direct.extend(planning.tools)
        files = next(m for m in middleware if isinstance(m, FilesystemMiddleware))
        direct.extend(t for t in files.tools if t.name != "execute")
        if document:
            direct.append(_document_tool(document, backend, permissions, context, config, reporter))
    turn = _Turn(
        model=model, system_prompt=system_prompt, tools=direct, skill_tools=skill_tools,
        middleware=middleware, state=state, context=context, config=config, reporter=reporter,
    )
    return await turn.run(UsageLimits(
        request_limit=EnvConfig.AGENT_MODEL_CALL_LIMIT, tool_calls_limit=EnvConfig.AGENT_TOOL_CALL_LIMIT,
    ))
