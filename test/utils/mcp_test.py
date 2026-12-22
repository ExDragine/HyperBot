# ruff: noqa: S101
"""Exercise the real HTTP MCP stack in an isolated process."""

import json
import subprocess
import sys
from pathlib import Path


def test_native_http_mcp_transport_and_cross_loop_tool_call(tmp_path):
    script = """
import asyncio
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
    from test.integration.sandbox_reads_case import exercise_sandbox
    asyncio.run(exercise_sandbox(entry))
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


def test_native_mcp_continuation(tmp_path):
    isolated = tmp_path / "standalone"
    isolated.mkdir()
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(  # noqa: S603 - local fixture with loopback-only MCP server
        [sys.executable, str(root / "test/integration/mcp_continuation_case.py"), str(root)],
        cwd=isolated,
        capture_output=True,
        text=True,
        timeout=75,
    )
    assert result.returncode == 0, result.stdout + result.stderr
