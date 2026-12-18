"""Python tool declarations shared by both runtimes, with no model-owned context."""

import inspect
from dataclasses import dataclass
from functools import cached_property, wraps
from types import FunctionType
from typing import Any, Literal, Protocol

type ToolConfig = dict[str, Any]


class NamedTool(Protocol):
    @property
    def name(self) -> str: ...


@dataclass(frozen=True, slots=True)
class ToolContext[Context, State]:
    context: Context
    config: ToolConfig
    state: State
    tool_call_id: str


@dataclass(frozen=True)
class ToolSpec:
    function: FunctionType
    response_format: Literal["content", "content_and_artifact"]

    @property
    def name(self) -> str:
        return self.function.__name__

    @property
    def description(self) -> str:
        return inspect.getdoc(self.function) or self.name

    @cached_property
    def legacy(self):
        """Expose LangGraph injection markers only to the legacy runtime."""
        from typing import Annotated

        from langchain.tools import ToolRuntime
        from langchain_core.runnables import RunnableConfig
        from langchain_core.tools import tool as legacy_tool
        from langgraph.prebuilt import InjectedState

        function = self.function
        if inspect.iscoroutinefunction(function):
            @wraps(function)
            async def invoke(*args, **kwargs):
                return await function(*args, **kwargs)
        else:
            @wraps(function)
            def invoke(*args, **kwargs):
                return function(*args, **kwargs)

        signature = inspect.signature(function)
        hints = dict(function.__annotations__)
        for name, marker in (("config", RunnableConfig), ("runtime", ToolRuntime), ("state", Annotated[dict | None, InjectedState])):
            if name in signature.parameters:
                hints[name] = marker
        wrapped: Any = invoke
        wrapped.__annotations__ = hints
        wrapped.__signature__ = signature.replace(parameters=[
            parameter.replace(annotation=hints.get(name, parameter.annotation))
            for name, parameter in signature.parameters.items()
        ])
        wrapped.__hyperbot_spec__ = self
        return legacy_tool(response_format=self.response_format)(wrapped)


def native_runtime() -> bool:
    from utils.configs import EnvConfig

    return getattr(EnvConfig, "AGENT_RUNTIME", "deepagents") == "pydantic_ai"


def tool(function=None, *, response_format="content"):
    """Record the Python implementation and its delivery contract once."""
    def register(fn):
        spec = ToolSpec(fn, response_format)
        return spec if native_runtime() else spec.legacy

    return register if function is None else register(function)


def for_runtime(item):
    """Rebind an imported declaration after a dashboard runtime switch."""
    if isinstance(item, ToolSpec):
        return item if native_runtime() else item.legacy
    implementation = getattr(item, "coroutine", None) or getattr(item, "func", None) or item
    spec = getattr(implementation, "__hyperbot_spec__", None)
    return spec if isinstance(spec, ToolSpec) and native_runtime() else item
