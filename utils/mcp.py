"""Native MCP tools with no interactive approval or form channel."""

import asyncio
import hashlib
import json

from fastmcp import Client
from fastmcp.client.elicitation import ElicitResult
from fastmcp.client.transports import StreamableHttpTransport
from pydantic_ai.mcp import MCPToolset


async def decline_elicitation(*_args) -> ElicitResult:
    """Never treat a remote form as authorization or request secrets in QQ."""
    return ElicitResult(action="decline")


def digest(data):
    encoded = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def _sandbox_read(tool):
    annotations = tool.annotations
    return (
        annotations is not None
        and annotations.read_only_hint is True
        and annotations.destructive_hint is not True
        and (not tool.execution or tool.execution.task_support in {None, "forbidden"})
    )


class BridgeClient(Client):
    """Keep FastMCP's parsing, transports and Pydantic AI's result mapping."""

    def __init__(self, entry, tools):
        if entry.get("transport", "http") not in {"http", "streamable_http"}:
            raise ValueError("Unsupported MCP transport")
        transport = StreamableHttpTransport(entry["url"], headers=entry.get("headers"))
        self.binding = digest(entry)
        self.sandbox_reads = {
            tool.name: tool for tool in tools or ()
            if tool.name in entry.get("sandbox_reads", ()) and _sandbox_read(tool)
        }
        super().__init__(transport, elicitation_handler=self.elicit)

    async def sandbox_read(self, name, arguments):
        """Recheck the operator grant and live definition. Never attach a deferred request."""
        from jsonschema.validators import validator_for
        from referencing import Registry

        from tools.mcp_client import _load_and_validate

        expected = self.sandbox_reads[name]
        schema = expected.input_schema
        validator_for(schema)(schema, registry=Registry()).validate(arguments)
        async with asyncio.timeout(15):
            entries = await asyncio.to_thread(_load_and_validate)
            entry = next((v for v in entries.values() if digest(v) == self.binding), None)
            if not entry or name not in entry.get("sandbox_reads", ()):
                raise PermissionError("MCP grant withdrawn")
            async with build_mcp_toolset(entry) as tools:
                matches = [item for item in await tools.list_tools() if item.name == name]
                if matches != [expected] or not _sandbox_read(matches[0]):
                    raise PermissionError("MCP tool changed")
                result = await tools.direct_call_tool(name, arguments)
                if isinstance(result, str | dict | list | int | float | bool):
                    return result
                raise ValueError("Unsupported MCP result")

    async def elicit(self, message, response_type, params, context):
        return await decline_elicitation()

    async def process(self, ctx, call, name, arguments):
        return await _invoke_tool(ctx, call, name, arguments)


async def _invoke_tool(ctx, call, name, arguments):
    from utils.agents.tool_errors import WEB_SEARCH_TOOL_NAMES, invoke_tool

    return await invoke_tool(
        ctx,
        name,
        arguments,
        lambda: call(name, arguments),
        read_only=name in WEB_SEARCH_TOOL_NAMES,
    )


def build_mcp_toolset(entry: dict, *, tools=None):
    client = BridgeClient(entry, tools)
    return MCPToolset(
        client,
        tools=tools,
        process_tool_call=client.process,
        prefer_tasks=True,
        tool_error_behavior="error",
        include_instructions=False,
    )
