"""Real CodeMode, Atlas and loopback FastMCP. No access to external services."""

# ruff: noqa: S101
import json
from pathlib import Path

from hyperbot import AccessContext, AdvancedHarness, Atlas, Identity
from pydantic_ai import RunContext, Tool

from test.integration.scripted_model import answer, scripted_model
from tools import mcp_client
from utils.agent_context import AgentContext
from utils.agents.private_turn import PrivateRun, private_run
from utils.agents.pydantic_runtime import run_pydantic
from utils.agents.workspace import prepare_workspace
from utils.tool_registry import ToolContext, tool


async def exercise_sandbox(entry):
    mcp_client._native_servers = None
    config = Path("mcp.json")
    with config.open("x", encoding="utf-8") as stream:
        json.dump({"local": {**entry, "sandbox_reads": ["echo"]}}, stream)
    access = AccessContext(identity=Identity(realm_id="qq:42", actor_id="7"), scope_id="private:7")
    root, memory = prepare_workspace("sandbox", "test")
    Path(root, "values.json").write_text('[{"x":10},{"x":12}]')
    calls = []

    @tool
    async def deepseek_web_search(query: str, runtime: ToolContext) -> str:
        """Look up public facts."""
        calls.append((query, runtime.context.user_id))
        return json.dumps({"results": [{"score": 20}]})

    @tool
    async def deepseek_web_fetch(url: str) -> str:
        """Read public URL."""
        calls.append(url)
        return json.dumps({"title": "example page"})

    async def fetch_page(ctx: RunContext, url: str) -> str:
        """Public HTTPS or github:owner/repo."""
        calls.append(url)
        return "release 1.0"

    async def host(turn):
        data = PrivateRun("7", harness=turn, tools=(Tool(fetch_page),), managed=frozenset({"fetch_page"}))
        observed = []
        code = """
rows = await sandbox_read(path='/values.json', as_json=True)
score = (await sandbox_search(query='test'))['results'][0]['score']
page = (await sandbox_fetch(url='https://example.org'))['title']
release = await sandbox_page(url='github:example/project')
result = await sandbox_mcp_echo(value=str(sum(r['x'] for r in rows) + score))
result['value'] + ' ' + page + ' ' + release
"""
        model = scripted_model(
            [answer(tool_calls=[{"name": "run_code", "id": "batch", "args": {"code": code}}]), answer("verified")],
            observe=lambda names, parts: observed.append((names, parts)),
        )
        with private_run.set(data):
            result = await run_pydantic(
                model=model,
                tools=[deepseek_web_search, deepseek_web_fetch],
                skill_tools=[],
                system_prompt="test",
                middleware=[],
                state={"messages": [{"role": "user", "content": "read batch"}]},
                context=AgentContext("7", None, None, root),
                config={},
                document=None,
                memory_dir=memory,
                profile="qq",
                allow_local_tools=True,
                reporter=None,
                read_only_tools={"deepseek_web_search", "deepseek_web_fetch"},
                mcp_loader=mcp_client.native_mcp_toolsets,
            )
        assert {"read_file", "echo", "fetch_page", "deepseek_web_search", "run_code"} <= observed[0][0]
        assert not any(n.startswith("sandbox_") for n in observed[0][0])
        assert "42 example page release 1.0" in str(observed[-1][1]), str(observed[-1][1])[-1200:]
        assert {"echo", "deepseek_web_search", "deepseek_web_fetch", "read_file", "fetch_page"} <= set(
            data.tool_names
        ), data.observations
        return result["messages"][-1].text

    async with Atlas(
        authorize=lambda *_: True, harness=host, advanced=AdvancedHarness(), verifier=lambda *_: True
    ) as agent:
        await agent.submit(access, "read-batch", "read batch", context={"private_autopilot": True})
        task = await agent.tick(access, "read-batch")
        assert task.status == "completed", (task, calls)
        assert calls == [("test", "7"), "https://example.org", "github:example/project"]
        assert not (await agent.trace(access, task.id))["receipts"]
    client = (await mcp_client.native_mcp_toolsets(set()))[0].client
    config.write_text(json.dumps({"local": entry}), encoding="utf-8")
    try:
        await client.sandbox_read("echo", {"value": "after revocation"})
    except PermissionError:
        pass
    else:
        raise AssertionError("MCP read grant was not rechecked")
