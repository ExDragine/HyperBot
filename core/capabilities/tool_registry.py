"""Bind query definitions to the native Pydantic AI tool lifecycle."""

from collections.abc import Awaitable, Callable
from types import FunctionType
from typing import Self

from pydantic_ai import RunContext, Tool
from pydantic_ai.tools import ToolAnnotations

from core.capabilities.declarations import NamedTool as NamedTool
from core.capabilities.declarations import PlatformQuery
from core.capabilities.declarations import ToolFailure as ToolFailure
from core.capabilities.declarations import ToolHTTPError as ToolHTTPError
from core.capabilities.declarations import ToolResult as ToolResult
from core.capabilities.declarations import ToolSpec as ToolSpec
from core.capabilities.declarations import tool as tool
from core.contracts.agent_context import AgentContext


class LocalQuery(Tool[AgentContext]):
    """Native text query. Only the host registry can grant read-only access."""

    def __init__(
        self, function: Callable[..., str | Awaitable[str]], *, name: str | None = None,
        description: str | None = None,
    ):
        super().__init__(
            function, name=name, description=description, sequential=True, max_retries=2,
            annotations=ToolAnnotations(read_only=True), metadata={"hyperbot_local": True},
        )
        if self.function_schema.return_schema.get("type") != "string":
            raise TypeError(f"LocalQuery {self.name} must declare a text return type")

    @classmethod
    def with_context(
        cls, handler: FunctionType,
    ) -> Callable[[Callable[..., Awaitable[str]]], Self]:
        """Reuse the public handler's name and docs, keeping the SDK entry's typed signature."""
        def register(entry: Callable[..., Awaitable[str]]) -> Self:
            # functools.wraps would make the SDK inspect the handler's private context parameter.
            entry.__doc__ = handler.__doc__
            return cls(entry, name=handler.__name__)

        return register

    @classmethod
    def platform(cls, spec: PlatformQuery):
        entry = spec.function
        # Construct a native entry without changing the declaration used by the QQ host.
        fn = FunctionType(entry.__code__, entry.__globals__, entry.__name__, entry.__defaults__, entry.__closure__)
        fn.__kwdefaults__ = entry.__kwdefaults__
        fn.__doc__ = entry.__doc__
        fn.__annotations__ = {**entry.__annotations__, "ctx": RunContext[AgentContext]}
        return cls(fn, name=spec.name)
