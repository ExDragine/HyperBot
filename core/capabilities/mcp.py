"""Native MCP tools with no interactive approval or form channel."""

import asyncio
import hashlib
import json

import httpx2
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


def _mcp_http_client(headers=None, timeout=None, auth=None, **_kwargs):
    # The MCP transport follows same-origin 307/308 itself, even when httpx
    # redirects are disabled. Keep its normal streaming timeouts.
    if timeout is None:
        timeout = httpx2.Timeout(30.0, read=300.0)
    return httpx2.AsyncClient(headers=headers, auth=auth, timeout=timeout, follow_redirects=False, max_redirects=0)


def _granted_read(entry, grant, tool):
    if tool.name not in entry.get(grant, ()):
        return False
    annotations = tool.annotations
    return (
        annotations is not None
        and annotations.read_only_hint is True
        and annotations.destructive_hint is not True
        and (grant != "retry_reads" or annotations.idempotent_hint is not False)
        and (not tool.execution or tool.execution.task_support in {None, "forbidden"})
    )


def require_unchanged_tool(expected, tools):
    """Reject both stale definitions and ambiguous names on this server."""
    matches = [item for item in tools if item.name == expected.name]
    if matches != [expected]:
        raise PermissionError("MCP tool changed")
    return matches[0]


class BridgeClient(Client):
    """Keep FastMCP's parsing, transports and Pydantic AI's result mapping."""

    def __init__(self, entry, tools, *, server_name=None):
        if entry.get("transport", "http") not in {"http", "streamable_http"}:
            raise ValueError("Unsupported MCP transport")
        transport = StreamableHttpTransport(
            entry["url"], headers=entry.get("headers"), httpx_client_factory=_mcp_http_client,
        )
        self._config_name = server_name
        self.binding = digest(entry)
        self.sandbox_reads = {t.name: t for t in tools or () if _granted_read(entry, "sandbox_reads", t)}
        self.retry_reads = {t.name: t for t in tools or () if _granted_read(entry, "retry_reads", t)}
        # SEP-2322 would reissue tools/call even for a state-only response.
        super().__init__(transport, elicitation_handler=self.elicit, input_required_max_rounds=0)

    async def _current_entry(self):
        from core.capabilities.mcp_client import _load_and_validate

        entries = await asyncio.to_thread(_load_and_validate)
        entry = entries.get(self._config_name)
        if not entry or digest(entry) != self.binding:
            raise PermissionError("MCP grant withdrawn")
        return entry

    async def _verify_read(self, grant, expected, tools):
        # The grant may have changed while waiting for the live listing.
        current = require_unchanged_tool(expected, tools)
        if not _granted_read(await self._current_entry(), grant, current):
            raise PermissionError("MCP grant withdrawn")

    async def sandbox_read(self, name, arguments):
        """Recheck the operator grant and live definition. Never attach a deferred request."""
        from jsonschema.validators import validator_for
        from referencing import Registry

        expected = self.sandbox_reads[name]
        schema = expected.input_schema
        validator_for(schema)(schema, registry=Registry()).validate(arguments)
        async with asyncio.timeout(15):
            entry = await self._current_entry()
            async with build_mcp_toolset(entry) as tools:
                await self._verify_read("sandbox_reads", expected, await tools.list_tools())
                result = await tools.direct_call_tool(name, arguments)
                if isinstance(result, str | dict | list | int | float | bool):
                    return result
                raise ValueError("Unsupported MCP result")

    async def elicit(self, message, response_type, params, context):
        return await decline_elicitation()

    async def process(self, ctx, call, name, arguments):
        from core.runtime.tool_errors import invoke_tool

        expected = self.retry_reads.get(name) if self._config_name is not None else None

        async def operation():
            # Recheck on every attempt, including after backoff. MCPToolset opens
            # sessions lazily when it has a kept discovery list.
            if self._config_name is not None:
                await self._current_entry()
            if expected is None:
                return await call(name, arguments)
            async with self:
                async with asyncio.timeout(15):
                    await self._verify_read("retry_reads", expected, await self.list_tools(cache_mode="bypass"))
                return await call(name, arguments)

        return await invoke_tool(ctx, name, arguments, operation, read_only=expected is not None)


def build_mcp_toolset(entry: dict, *, tools=None, server_name=None):
    client = BridgeClient(entry, tools, server_name=server_name)
    return MCPToolset(
        client,
        tools=tools,
        process_tool_call=client.process,
        prefer_tasks=True,
        tool_error_behavior="error",
        include_instructions=False,
    )
