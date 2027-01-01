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
from core.contracts.agent_context import AgentContext
from core.runtime.pydantic_runtime import run_pydantic
from core.runtime.session_context import SessionWindow
from core.runtime.workspace import prepare_workspace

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


def test_provider_receives_only_the_retained_window_on_retry(tmp_path):
    """Inspect the real SDK's serialized request, including a 503 immediately after compaction."""
    script = r'''
import asyncio
import json
import sys
from io import BytesIO

sys.path.insert(0, sys.argv[1])
from httpx2 import AsyncClient, MockTransport, Response
from openai import AsyncOpenAI
from PIL import Image
from pydantic_ai import RunContext, Tool
from pydantic_ai.messages import BinaryContent
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider

from core.contracts.agent_context import AgentContext
from core.runtime import inputs
from core.runtime.media_inputs import MediaInputs
from core.runtime.pydantic_runtime import run_pydantic
from core.runtime.session_context import SessionWindow
from core.runtime.workspace import prepare_workspace

inputs.model_supports = lambda *args, **kwargs: True
requests, executions = [], []
buffer = BytesIO()
Image.new("RGB", (3, 3), "blue").save(buffer, format="PNG")
image = BinaryContent(buffer.getvalue(), media_type="image/png")

async def fetch(ctx: RunContext, number: int):
    executions.append(number)
    if number == 8:
        ctx.request_compaction()
    return [f"evidence-{number}", image] if number in (0, 8) else f"evidence-{number}"

def respond(request):
    messages = json.loads(request.content)["messages"]
    step = len(requests)
    requests.append(messages)
    if step == 9:
        return Response(503, json={"error": {"message": "transient"}})
    message = {"role": "assistant", "content": "done"}
    if step < 9:
        message.update(content=None, tool_calls=[{
            "id": f"fetch-{step}", "type": "function",
            "function": {"name": "fetch", "arguments": json.dumps({"number": step})},
        }])
    return Response(200, json={
        "id": f"reply-{step}", "created": 1, "object": "chat.completion", "model": "offline",
        "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if step < 9 else "stop"}],
    })

async def main():
    root, memory = prepare_workspace("sandbox", "actor")
    async with AsyncClient(transport=MockTransport(respond)) as client:
        sdk = AsyncOpenAI(api_key="offline", http_client=client, max_retries=0)
        model = OpenAIChatModel("offline", provider=OpenAIProvider(openai_client=sdk))
        result = await run_pydantic(
            model=model, tools=[Tool(fetch)], skill_tools=[], system_prompt="prefix",
            middleware=[MediaInputs("offline", max_images=1, max_bytes=1024)],
            state={"messages": [{"role": "user", "content": "prior question"},
                                {"role": "assistant", "content": "prior reply"},
                                {"role": "user", "content": "current question"}]},
            context=AgentContext("actor", None, None, root), document=None, memory_dir=memory, profile="qq",
            session_window=SessionWindow(), allow_local_tools=True, reporter=None,
        )
    assert result["messages"][-1].text == "done"
    assert len(requests) == 11 and executions == list(range(9))
    assert "prior question" in str(requests[0]) and "prior reply" in str(requests[0])
    assert all(str(messages).count("current question") == 1 for messages in requests)
    assert "evidence-0" in str(requests[1]) and str(requests[1]).count("data:image/png") == 1
    assert requests[-2] == requests[-1]
    final = requests[-1]
    assert "prior question" not in str(final) and "prior reply" not in str(final)
    assert "evidence-0" not in str(final) and "evidence-8" in str(final)
    assert str(final).count("data:image/png") == 1
    calls = [call["id"] for row in final for call in row.get("tool_calls", [])]
    receipts = [row["tool_call_id"] for row in final if row["role"] == "tool"]
    assert calls == receipts and calls[-1] == "fetch-8" and "fetch-0" not in calls
    assert len([m for m in result["messages"] if m.role == "tool"]) == 9

asyncio.run(main())
'''
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script, str(Path(__file__).resolve().parents[2])],
        cwd=tmp_path, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
