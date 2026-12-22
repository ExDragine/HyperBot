"""Build native MCPToolsets. The QQ host can checkpoint modern calls at protocol boundaries."""

import asyncio

from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from hyperbot import Denied
from hyperbot.core import digest
from pydantic_ai.mcp import MCPToolset

from utils.agents.mcp_forms import decline_elicitation as decline_elicitation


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

    bridge = None

    def __init__(self, entry, tools):
        if entry.get("transport", "http") not in {"http", "streamable_http"}:
            raise ValueError("Unsupported MCP transport")
        transport = StreamableHttpTransport(entry["url"], headers=entry.get("headers"))
        self.binding = digest(entry)
        self.schemas = {tool.name: digest(tool.input_schema) for tool in tools or ()}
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
        if self.bridge:
            return await self.bridge.legacy(self, params)
        return await decline_elicitation()

    async def call_tool_mcp(self, name, arguments, progress_handler=None, timeout=None, meta=None):
        if self.bridge and self.initialize_result is None:
            return await self.bridge.exchange(self, name, arguments, meta)
        if self.bridge and self.bridge.pending:
            raise Denied("MCP server no longer supports resumption")
        return await super().call_tool_mcp(name, arguments, progress_handler, timeout, meta)

    async def process(self, ctx, call, name, arguments):
        if self.bridge:
            return await self.bridge.start(ctx, call, name, arguments)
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
