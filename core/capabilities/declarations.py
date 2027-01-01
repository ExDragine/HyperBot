"""Pure local tool declarations. The host never imports the model SDK."""

import inspect
from dataclasses import dataclass
from functools import cached_property
from types import FunctionType
from typing import Any, NamedTuple, Protocol, get_args, get_type_hints

from core.contracts.agent_context import AgentContext
from core.contracts.tools import ToolFailure as ToolFailure


@dataclass(frozen=True)
class QueryContext:
    deps: AgentContext


@dataclass(frozen=True)
class PlatformQuery:
    name: str
    function: FunctionType

    @classmethod
    def with_context(cls, handler):
        def register(entry):
            entry.__doc__ = handler.__doc__
            return cls(handler.__name__, entry)
        return register


class ToolHTTPError(Exception):
    """Keep the response for status and Retry-After, without copying its body into the error."""

    def __init__(self, response):
        self.response = response
        super().__init__(f"HTTP {response.status_code}")


class NamedTool(Protocol):
    @property
    def name(self) -> str: ...


class ToolResult(NamedTuple):
    """Model-visible content paired with a local artifact for delivery."""

    content: str | list[dict]
    artifact: Any = None


@dataclass(frozen=True)
class ToolSpec:
    function: FunctionType

    @property
    def name(self) -> str:
        return self.function.__name__

    @property
    def description(self) -> str:
        return inspect.getdoc(self.function) or self.name

    @cached_property
    def returns_artifact(self) -> bool:
        result = get_type_hints(self.function).get("return")
        return result is ToolResult or ToolResult in get_args(result)

    def __call__(self, *args, **kwargs):
        return self.function(*args, **kwargs)


def tool(function: FunctionType) -> ToolSpec:
    return ToolSpec(function)
