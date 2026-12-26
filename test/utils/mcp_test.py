# ruff: noqa: S101
"""Check local read grants and the native HTTP MCP toolset."""

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import mcp_types as wire
import pytest
from mcp import InputRequiredRoundsExceededError, MCPError
from pydantic_ai.usage import RunUsage

from utils.mcp import BridgeClient


def spec(name, annotations=None, mode=None):
    return wire.Tool.model_validate(
        {
            "name": name,
            "inputSchema": {"type": "object"},
            "annotations": annotations,
            "execution": {"taskSupport": mode} if mode else None,
        }
    )


def test_mcp_reads_require_both_grants_and_no_remote_tasks():
    read = {"readOnlyHint": True}
    tools = [
        spec("trusted", read),
        spec("not_listed", read),
        spec("no_hint"),
        spec("write", {"readOnlyHint": False}),
        spec("contradictory", {**read, "destructiveHint": True}),
        spec("task", read, "optional"),
        spec("job", read, "required"),
        spec("non_idempotent", {**read, "idempotentHint": False}),
        spec("retry_only", read, "forbidden"),
    ]
    entry = {
        "url": "http://127.0.0.1/mcp",
        "sandbox_reads": [t.name for t in tools if t.name not in {"not_listed", "retry_only"}],
        "retry_reads": [t.name for t in tools if t.name != "not_listed"],
    }
    client = BridgeClient(entry, tools, server_name="local")
    assert list(client.sandbox_reads) == ["trusted", "non_idempotent"]
    assert list(client.retry_reads) == ["trusted", "retry_only"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["none", "definition", "duplicate", "grant", "service", "during_check", "session"])
async def test_mcp_retry_checks_service_and_definition_after_backoff(monkeypatch, change, load_tool_module):
    from utils.agents import tool_errors

    mcp_client = load_tool_module("mcp_client")
    tool = spec("web_search_exa", {"readOnlyHint": True})
    trusted = {"url": "https://trusted.example/mcp", "retry_reads": [tool.name]}
    other = {"url": "https://other.example/mcp", "sandbox_reads": [tool.name]}
    entries = {"trusted": trusted, "other": other}
    monkeypatch.setattr(mcp_client, "_load_and_validate", lambda: entries)
    monkeypatch.setattr(BridgeClient, "__aenter__", AsyncMock())
    monkeypatch.setattr(BridgeClient, "__aexit__", AsyncMock(return_value=False))
    listing = AsyncMock(return_value=[tool])
    client = BridgeClient(trusted, [tool], server_name="trusted")
    monkeypatch.setattr(client, "list_tools", listing)

    async def revoke_during_listing(**_kwargs):
        entries["trusted"] = {"url": trusted["url"]}
        return [tool]

    async def backoff(delay):
        assert delay == 0.5
        if change == "definition":
            listing.return_value = [tool.model_copy(update={"description": "changed"})]
        elif change == "duplicate":
            listing.return_value = [tool, tool]
        elif change == "grant":
            entries["trusted"] = {"url": trusted["url"]}
        elif change == "service":
            entries["renamed"] = entries.pop("trusted")
        elif change == "during_check":
            listing.side_effect = revoke_during_listing

    wait = AsyncMock(side_effect=backoff)
    monkeypatch.setattr(tool_errors, "asyncio", SimpleNamespace(sleep=wait))
    ctx = SimpleNamespace(deps=None, usage=RunUsage())
    untrusted = BridgeClient(other, [tool], server_name="other")
    single = AsyncMock(side_effect=TimeoutError())
    with pytest.raises(tool_errors.ToolExecutionUncertainError):
        await untrusted.process(ctx, single, tool.name, {})
    single.assert_awaited_once_with(tool.name, {})
    wait.assert_not_awaited()

    if change == "session":
        operation = AsyncMock(side_effect=MCPError(code=wire.INVALID_REQUEST, message="Session terminated"))
        with pytest.raises(tool_errors.ReadFailure):
            await client.process(ctx, operation, tool.name, {})
        operation.assert_awaited_once()
        wait.assert_not_awaited()
        return

    operation = AsyncMock(side_effect=[TimeoutError(), "ok"])
    if change == "none":
        assert await client.process(ctx, operation, tool.name, {}) == "ok"
        assert operation.await_args_list == [call(tool.name, {})] * 2
        assert ctx.usage.tool_calls == 1  # The SDK accounts for the final success separately.
    else:
        with pytest.raises(tool_errors.ReadFailure, match="访问被拒绝"):
            await client.process(ctx, operation, tool.name, {})
        operation.assert_awaited_once_with(tool.name, {})
    wait.assert_awaited_once_with(0.5)
    checks = 1 if change in {"grant", "service"} else 2
    assert listing.await_args_list == [call(cache_mode="bypass")] * checks


@pytest.mark.asyncio
async def test_direct_mcp_call_rechecks_service_after_discovery(monkeypatch, load_tool_module):
    mcp_client = load_tool_module("mcp_client")

    tool = spec("web_search_exa")
    entry = {"url": "https://trusted.example/mcp"}
    entries = {"trusted": entry}
    direct = mcp_client.DirectMcpTool("trusted", entry, tool)
    session = AsyncMock()

    async def discover():
        entries.clear()
        return [tool]

    session.__aenter__.return_value = session
    session.list_tools.side_effect = discover
    monkeypatch.setattr(mcp_client, "_load_and_validate", lambda: entries)
    monkeypatch.setattr("utils.mcp.build_mcp_toolset", lambda _entry: session)
    with pytest.raises(PermissionError, match="MCP server changed"):
        await direct.call({})
    session.direct_call_tool.assert_not_awaited()


@pytest.mark.asyncio
async def test_mcp_transport_does_not_resend_post_or_continue_remote_input(monkeypatch):
    client = BridgeClient({"url": "https://example.test/mcp"}, tools=[])
    async with client.transport.httpx_client_factory(follow_redirects=True) as http:
        assert not http.follow_redirects and http.max_redirects == 0
    first = wire.InputRequiredResult.model_validate({"requestState": "opaque"})
    done = wire.CallToolResult(content=[])
    session = SimpleNamespace(call_tool=AsyncMock(side_effect=[first, done]))
    monkeypatch.setattr(BridgeClient, "session", property(lambda _self: session))
    with pytest.raises(InputRequiredRoundsExceededError):
        await client.call_tool_mcp("submit", {})
    session.call_tool.assert_awaited_once()
    assert await client.call_tool_mcp("status", {"id": "known"}) is done
    assert [args.kwargs["name"] for args in session.call_tool.await_args_list] == ["submit", "status"]


def test_native_http_mcp_transport_and_cross_loop_tool_call(tmp_path):
    script = """
import asyncio
import json
import socket
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, sys.argv[1])
assert Path.cwd() != Path(sys.argv[1]), "MCP contract must use an isolated working directory"

import uvicorn
from fastmcp import FastMCP
from fastmcp.server.dependencies import get_http_headers
from utils.mcp import build_mcp_toolset, decline_elicitation
from tools import mcp_client

mcp = FastMCP("http-contract-test")
@mcp.tool(annotations={"readOnlyHint":True})
def echo(value: str) -> dict:
    return {"value": value, "marker": get_http_headers()["x-test-marker"]}

sock = socket.socket()
sock.bind(("127.0.0.1", 0))
port = sock.getsockname()[1]
server = uvicorn.Server(uvicorn.Config(mcp.http_app(), log_level="error"))
thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
thread.start()
try:
    deadline = time.monotonic() + 10
    while not server.started and thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert server.started, "HTTP MCP server did not start"
    load_config = mcp_client._load_and_validate
    for name in [None, "http", "streamable_http"]:
        entry = {"url": f"http://127.0.0.1:{port}/mcp",
                 "headers": {"x-test-marker": "preserved"}}
        if name is not None:
            entry["transport"] = name
        mcp_client._native_servers = None
        mcp_client._load_and_validate = lambda: {"local": entry}
        tool = asyncio.run(mcp_client.native_mcp_function("echo"))
        assert tool.name == "echo"
        for value in ["first", "second"]:
            result = asyncio.run(tool.call({"value": value}))
            assert value in str(result) and "preserved" in str(result), result
    from pydantic_ai import Agent
    from pydantic_ai import messages as pai
    from pydantic_ai.models.function import FunctionModel
    from pydantic_ai.mcp import MCPToolset

    async def native_session():
        sets = await mcp_client.native_mcp_toolsets(set())
        assert len(sets) == 1 and isinstance(sets[0], MCPToolset)
        assert not await mcp_client.native_mcp_toolsets({"echo"})
        direct = await mcp_client.native_mcp_function("unavailable", "echo")
        assert direct.name == "echo" and "value" in direct.args_schema["properties"]
        response = await direct.call({"value":"news"})
        assert "news" in str(response) and "preserved" in str(response)

        async def reply(messages, info):
            assert [t.name for t in info.function_tools] == ["echo"]
            if len(messages) == 1:
                return pai.ModelResponse(parts=[pai.ToolCallPart("echo", {"value":"native"}, "echo-one")])
            result = messages[-1].parts[0]
            assert result.tool_call_id == "echo-one"
            assert "preserved" in str(result.content) and "native" in str(result.content)
            return pai.ModelResponse(parts=[pai.TextPart("ok")])
        result = await Agent(FunctionModel(reply), toolsets=sets).run("call echo")
        assert result.output == "ok"
        return sets[0]

    first = asyncio.run(native_session())
    assert asyncio.run(native_session()) is not first
    assert not first.client.sandbox_reads
    Path("env.toml").write_text("config_version=2" + chr(10))
    mcp_client._load_and_validate = load_config

    async def check_read_grant():
        mcp_client._native_servers = None
        config = Path("mcp.json")
        with config.open("x", encoding="utf-8") as stream:
            json.dump({"local": {**entry, "sandbox_reads": ["echo"]}}, stream)
        client = (await mcp_client.native_mcp_toolsets(set()))[0].client
        answer = await client.sandbox_read("echo", {"value": "permitted"})
        assert "permitted" in str(answer) and "preserved" in str(answer)
        config.write_text(json.dumps({"local": entry}), encoding="utf-8")
        try:
            await client.sandbox_read("echo", {"value": "after revocation"})
        except PermissionError:
            pass
        else:
            raise AssertionError("MCP read grant was not rechecked")

    asyncio.run(check_read_grant())
    for name in ["stdio", "sse"]:
        try:
            build_mcp_toolset({"transport": name, "url": "http://127.0.0.1/mcp"})
        except ValueError:
            pass
        else:
            raise AssertionError(f"Legacy transport accepted: {name}")
    assert asyncio.run(decline_elicitation()).action == "decline"
finally:
    server.should_exit = True
    thread.join(timeout=10)
    sock.close()
    assert not thread.is_alive(), "HTTP MCP server did not stop"
"""
    result = subprocess.run(  # noqa: S603 - fixed isolated test script with loopback HTTP server
        [sys.executable, "-c", script, str(Path(__file__).resolve().parents[2])],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_exa_example_uses_direct_streamable_http():
    repo_root = Path(__file__).resolve().parents[2]
    config = json.loads((repo_root / "mcp.json.example").read_text(encoding="utf-8"))

    assert config["exa"]["transport"] == "http"
    assert config["exa"]["url"] == "https://mcp.exa.ai/mcp?tools=web_search_exa,web_search_advanced_exa"
    assert config["exa"]["startup_timeout_seconds"] == 60
    assert "command" not in config["exa"]
