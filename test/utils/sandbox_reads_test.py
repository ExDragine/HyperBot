"""Host-side boundaries for tools folded into Harness CodeMode."""

# ruff: noqa: S101
from types import SimpleNamespace

import mcp_types as wire
import pytest
from hyperbot import AdvancedHarness
from pydantic_ai import Tool, ToolFailed
from pydantic_ai.messages import ToolCallPart, ToolReturnPart

from utils.agents.harness_workspace import HarnessWorkspace
from utils.agents.private_turn import PrivateRun
from utils.agents.sandbox_reads import _file, install_reads, observe_reads
from utils.mcp import BridgeClient


@pytest.mark.asyncio
async def test_only_small_complete_files_in_current_workspace(tmp_path):
    root, memory = tmp_path / "chat", tmp_path / "dm-1"
    root.mkdir()
    memory.mkdir()
    workspace = HarnessWorkspace(root, memory, blocked=["/withdrawn"])
    read = _file(workspace).function
    (memory / "SOUL.md").write_text("private")
    (root / "withdrawn").write_text("recalled")
    (root / "link").symlink_to(memory / "SOUL.md")
    (root / "large").write_bytes(b"x" * (128 * 1024 + 1))
    (root / "binary").write_bytes(b"\xff")
    for path in ("/memory/dm-1/SOUL.md", "/withdrawn", "../dm-1/SOUL.md", "/link", "/binary", "/large"):
        with pytest.raises(ToolFailed):
            await read(path)
    for data in ('[{"key": 2}', '{"key":1, "key":2}', '{"n":NaN}', "[42] trailing"):
        (root / "data.json").write_text(data)
        with pytest.raises(ToolFailed):
            await read("data.json", as_json=True)
    (root / "data.json").write_text('[{"value":42}]')
    assert await read("/data.json", as_json=True) == [{"value": 42}]


def test_mcp_reads_require_both_grants_and_no_remote_tasks():
    def spec(name, annotations=None, mode=None):
        return wire.Tool.model_validate(
            {
                "name": name,
                "inputSchema": {"type": "object"},
                "annotations": annotations,
                "execution": {"taskSupport": mode} if mode else None,
            }
        )

    read = {"readOnlyHint": True}
    tools = [
        spec("trusted", read),
        spec("not_listed", read),
        spec("no_hint"),
        spec("write", {"readOnlyHint": False}),
        spec("contradictory", {**read, "destructiveHint": True}),
        spec("task", read, "optional"),
        spec("job", read, "required"),
    ]
    entry = {"url": "http://127.0.0.1/mcp", "sandbox_reads": [t.name for t in tools if t.name != "not_listed"]}
    assert list(BridgeClient(entry, tools).sandbox_reads) == ["trusted"]


@pytest.mark.parametrize("mode", ["planning", "delegated", "code_off", "no_scope", "no_local_tools"])
def test_sandbox_never_expands_scope(mode):
    async def fetch_page(url: str):
        return url

    async def send_message(text: str):
        return text

    turn = SimpleNamespace(registry={}, sandbox_sources={}, mcp=None, tools={}, read_only_tools=set())
    harness = SimpleNamespace(
        advanced=AdvancedHarness(code=mode != "code_off"),
        task=SimpleNamespace(delegated=mode == "delegated"),
        planning=mode == "planning",
    )
    run = PrivateRun(
        "1",
        harness=harness,
        tools=(Tool(fetch_page), Tool(send_message)),
        scopes=frozenset() if mode == "no_scope" else None,
    )
    tools = []
    install_reads(turn, run, None if mode == "no_local_tools" else object(), tools)
    assert not tools and not turn.sandbox_sources and not harness.advanced.sandbox_reads


def test_nested_evidence_requires_matching_unblocked_native_receipt():
    run = PrivateRun("1")
    sources = {"sandbox_page": "fetch_page"}
    call = ToolCallPart("sandbox_page", {"url": "https://example.org"}, "a")
    result = ToolReturnPart("sandbox_page", "real", "a")
    outer = ToolReturnPart("run_code", "fabricated source", "top", metadata={"tool_calls": {"a": call}})
    observe_reads(run, sources, outer)
    outer.metadata["tool_returns"] = {"a": ToolReturnPart("sandbox_page", "fake", "other")}
    observe_reads(run, sources, outer)
    outer.metadata["tool_returns"] = {
        "a": ToolReturnPart("sandbox_page", "blocked", "a", metadata={"prompt_injection": True})
    }
    observe_reads(run, sources, outer)
    assert run.failed_web_read and not run.observations
    outer.metadata["tool_returns"] = {"a": result}
    observe_reads(run, sources, outer)
    assert run.observations == ["fetch_page real"]
