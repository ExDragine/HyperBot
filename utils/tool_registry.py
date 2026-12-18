"""Python tool declarations for Pydantic AI, with no model-owned context."""

import inspect
from dataclasses import dataclass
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

    def __call__(self, *args, **kwargs):
        return self.function(*args, **kwargs)


def tool(function=None, *, response_format="content"):
    """Record the Python implementation and its delivery contract once."""
    def register(fn):
        return ToolSpec(fn, response_format)

    return register if function is None else register(function)
