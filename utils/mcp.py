"""Build per-runtime MCP clients from HyperBot server entries."""

from typing import TYPE_CHECKING

from fastmcp import Client
from fastmcp.client.elicitation import ElicitResult
from fastmcp.client.transports import StreamableHttpTransport

if TYPE_CHECKING:
    from langchain.mcp import MCPAdapter


async def decline_elicitation(*_args) -> ElicitResult:
    """HyperBot has no MCP question/resume UI; never suspend an Agent turn."""
    return ElicitResult(action="decline")


def _client(entry: dict) -> Client:
    """Connect HTTP MCP endpoints, preserving headers and unprefixed tool names."""
    transport_name = entry.get("transport", "http")
    if transport_name not in {"http", "streamable_http"}:
        raise ValueError(f"Unsupported MCP transport: {transport_name}")
    transport = StreamableHttpTransport(entry["url"], headers=entry.get("headers"))
    return Client(transport, elicitation_handler=decline_elicitation)


def build_mcp_adapter(entry: dict) -> MCPAdapter:
    from langchain.mcp import MCPAdapter

    return MCPAdapter(_client(entry))


async def _invoke_once(ctx, call, name, arguments):
    from utils.agents.tool_errors import WEB_SEARCH_TOOL_NAMES, tool_failure

    try:
        return await call(name, arguments)
    except Exception as exc:
        return tool_failure(exc, name, arguments, read_only=name in WEB_SEARCH_TOOL_NAMES)


def build_mcp_toolset(entry: dict, *, tools=None):
    from pydantic_ai.mcp import MCPToolset

    return MCPToolset(
        _client(entry), tools=tools, process_tool_call=_invoke_once,
        prefer_tasks=False, tool_error_behavior="error", include_instructions=False,
    )
