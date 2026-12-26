# ruff: noqa: S101
"""Exercise the Harness workspace in an isolated process without provider calls."""

import subprocess
import sys
from pathlib import Path


def test_stable_prefix_file_search_and_skill_catalog(tmp_path):
    script = r'''
import asyncio
import sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from test.integration.scripted_model import answer, scripted_model, exercise, pai

async def main():
    calls = []
    model = scripted_model([
        answer(tool_calls=[{"name":"search_files","args":{"pattern":"(?i)hyperbot","include_glob":"*.txt"},"id":"find"}]),
        answer("found"),
    ], observe=lambda names, parts: calls.append((names, parts)))
    root = Path("sandbox/workspaces/test")
    root.mkdir(parents=True)
    (root / "case.txt").write_text("HyperBot")
    await exercise(model, [])
    assert len(calls) == 2
    for names, parts in calls:
        assert {"load_capability", "search_files"} <= names
        assert "stable prefix" in parts[0].content and "weather-hazards" in parts[0].content
    hit = next(m for m in calls[1][1] if isinstance(m, pai.ToolReturnPart))
    assert "case.txt" in hit.content and "HyperBot" in hit.content, hit

asyncio.run(main())
'''
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script, str(Path(__file__).resolve().parents[2])],
        cwd=tmp_path, capture_output=True, text=True, timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_compaction_keeps_native_tool_pairs_even_with_reused_ids(tmp_path):
    script = r'''
import asyncio
import sys
sys.path.insert(0, sys.argv[1])
from pydantic_ai import RunContext, Tool
from test.integration.scripted_model import answer, exercise, scripted_model, pai
from utils.agent_context import AgentContext
from utils.agents.pydantic_runtime import run_pydantic
from utils.agents.session_context import SessionWindow
from utils.agents.workspace import prepare_workspace

async def fetch(ctx: RunContext, number: int) -> str:
    if number == 8:
        ctx.request_compaction()
    return f"evidence-{number}"

async def main():
    calls = []
    # Reuse one ID in two different retained responses. Pair by native position.
    responses = [answer(tool_calls=[{"name":"fetch","args":{"number":i},"id":str(min(i,7))}]) for i in range(9)]
    model = scripted_model([*responses, answer("done")], observe=lambda names, parts: calls.append(parts))
    result = await exercise(model, [Tool(fetch)], prompt="initial question")
    assert result["messages"][-1].text == "done"
    final = calls[-1]
    assert any(isinstance(p, pai.CompactionPart) for p in final)
    retained = [p.content for p in final if isinstance(p, pai.ToolReturnPart)]
    assert "evidence-0" not in retained and retained[-2:] == ["evidence-7", "evidence-8"], retained
    assert sum(isinstance(p, pai.UserPromptPart) and p.content == "initial question" for p in final) == 1
    assert [p.args_as_dict()["number"] for p in final if isinstance(p, pai.ToolCallPart)] == [
        int(s.split("-")[-1]) for s in retained
    ]

    # The first historical QQ question must never displace the actual request.
    root, memory = prepare_workspace("sandbox", "actor")
    calls.clear()
    model = scripted_model([*responses, answer("done")], observe=lambda names, parts: calls.append(parts))
    await run_pydantic(
        model=model, tools=[Tool(fetch)], skill_tools=[], system_prompt="prefix", middleware=[],
        state={"messages":[{"role":"user", "content":"old question"}, {"role":"assistant", "content":"old answer"},
                           {"role":"user", "content":"current question"}]},
        context=AgentContext("actor", None, None, root), document=None, memory_dir=memory, profile="qq",
        session_window=SessionWindow(), allow_local_tools=True, reporter=None,
    )
    assert "old question" in str(calls[0])
    assert "old question" not in str(calls[-1])
    assert sum(isinstance(p, pai.UserPromptPart) and p.content == "current question" for p in calls[-1]) == 1
    assert any(isinstance(p, pai.CompactionPart) for p in calls[-1])

asyncio.run(main())
'''
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script, str(Path(__file__).resolve().parents[2])],
        cwd=tmp_path, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
