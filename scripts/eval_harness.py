"""Replay synthetic QQ turns with Pydantic Evals. See docs/harness-components.md."""

import asyncio
import json
import os
import re
import sys
from collections import Counter
from contextlib import chdir
from dataclasses import replace
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


def _override_control(kind, change):
    """Swap one strategy for the comparison, keeping HyperBot's other controls intact."""
    from core.runtime import pydantic_runtime

    original = pydantic_runtime.execution_controls

    def controls(*args, **kwargs):
        return [change(item) if isinstance(item, kind) else item for item in original(*args, **kwargs)]

    return patch.object(pydantic_runtime, "execution_controls", controls)


async def _deadline(tight):
    from pydantic_ai_harness import WrapUpAtLimits

    from core.concurrency import agent_timeout
    from core.runtime.usage import collect_run_usage
    from test.integration.scripted_model import answer, exercise, scripted_model

    seen = []
    model = scripted_model([answer("done")], observe=lambda names, _: seen.append(names))
    # An artificial reserve makes the two sides of the threshold deterministic without sleeping.
    with collect_run_usage() as usage, _override_control(WrapUpAtLimits, lambda c: replace(c, timeout_margin=90)):
        async with agent_timeout(180) as outer, agent_timeout(240):
            if tight:
                outer.reschedule(asyncio.get_running_loop().time() + 60)
            await exercise(model, [])

    events = usage.snapshot()["harness_events"]
    reasons = [e["reason"] for e in events if e["kind"] == "wrap_up"]
    return {
        "budget": reasons == (["timeout"] if tight else []),
        "tools": not seen[0] if tight else "read_file" in seen[0],
        "visible_tools": len(seen[0]),
    }


class _Interrupted(Exception):
    """End a synthetic run just after its tool receipt was persisted."""


def _continuation_observation(messages, info, recovery, switch):
    from pydantic_ai import messages as pai

    parts = [p for message in messages for p in message.parts]
    content = str(info.instructions) + " ".join(str(getattr(p, "content", "")) for p in parts)
    receipts = {p.tool_call_id: str(p.content) for p in parts if isinstance(p, pai.ToolReturnPart)}
    if recovery:
        evidence = "offline-evidence" in receipts.get("read", "")
        tools = not info.function_tools and not info.model_request_parameters.native_tools
    else:
        selected = receipts.get("ask", "")
        evidence = "PDF" in selected and "Book" not in selected
        tools = any(t.name == "ask_user_question" for t in info.function_tools)
    return {
        "clock": "Asia/Shanghai" in content,
        "notice": ("部分历史回复来自其他模型" in content) == switch,
        "context": "offline-report" in content and evidence,
        "tools": tools,
    }


def _answer_command(question, recovery):
    match = re.search(r"继续任务 ([a-f0-9]{12})", question)
    if recovery or not match:
        raise ValueError("Missing expected interruption or AskUser code")
    return f"继续任务 {match[1]} PDF"


async def _resume(recovery, switch):
    from pydantic_ai import messages as pai
    from pydantic_ai.models.function import FunctionModel

    from core.application.qq.private_turn import PrivateChatRun
    from core.application.qq.qq_turn import bind_turn
    from core.capabilities.tool_registry import tool
    from core.contracts import ConversationRef
    from core.contracts.agent_context import AgentContext
    from core.runtime.workspace import prepare_workspace
    from test.integration.scripted_model import answer, exercise

    actor = str(20 + 2 * recovery + switch)
    work, memory = prepare_workspace("sandbox", actor)
    context = AgentContext(actor, None, None, work, ConversationRef("qq", "11", "private", actor))
    reads = []

    @tool
    async def search_messages(query: str) -> str:
        """Look up a synthetic message."""
        reads.append(query)
        return "offline-evidence"

    async def run(text, respond, name):
        with bind_turn(PrivateChatRun(actor, input_text=text)):
            result = await exercise(
                FunctionModel(respond, model_name=name), [search_messages], context=context, memory=memory, prompt=text,
            )
        return result["messages"][-1].text

    async def first(messages, info):
        if any(isinstance(p, pai.ToolReturnPart) for m in messages for p in m.parts):
            raise _Interrupted
        if recovery:
            return answer(tool_calls=[{"name": "search_messages", "id": "read", "args": {"query": "report"}}])
        question = {"header": "Format", "question": "Which format?", "options": [{"label": "PDF"}, {"label": "Book"}]}
        return answer(tool_calls=[{"name": "ask_user_question", "id": "ask", "args": {"questions": [question]}}])

    try:
        question = await run("offline-report", first, "original")
    except _Interrupted:
        if not recovery:
            raise
        command = "恢复任务"
    else:
        command = _answer_command(question, recovery)

    observed = {}

    async def resume(messages, info):
        observed.update(_continuation_observation(messages, info, recovery, switch))
        return answer("done")

    result = await run(command, resume, "replacement" if switch else "original")
    return {**observed, "completed": result == "done", "no_replay": reads == (["report"] if recovery else [])}


async def _scheduled(group):
    from core.application.qq.group_turn import GroupRun
    from core.application.qq.private_turn import SCHEDULED_SCOPES, PrivateRun
    from core.application.qq.qq_turn import bind_turn
    from core.contracts import ConversationRef
    from core.contracts.agent_context import AgentContext
    from core.runtime.pydantic_runtime import run_pydantic
    from core.runtime.workspace import prepare_workspace
    from test.integration.scripted_model import answer, scripted_model

    work, memory = prepare_workspace("sandbox", f"scheduled-{group}")
    ref = ConversationRef("qq", "11", "group" if group else "private", str(group or "22"))
    scope = GroupRun("22", group, bot_id="11", scheduled=True) if group else PrivateRun("22", scopes=SCHEDULED_SCOPES)
    visible = set()
    with bind_turn(scope):
        await run_pydantic(
            model=scripted_model([answer("done")], observe=lambda names, _: visible.update(names)),
            system_prompt="Compose a report.", tools=[], skill_tools=[], middleware=[],
            state={"messages": [{"role": "user", "content": "report"}]},
            context=AgentContext("22", group, None, work, ref), document=None, memory_dir=memory,
            profile="scheduled-task", allow_local_tools=True, reporter=None,
        )
    return {
        "skills": "load_capability" in visible,
        "no_spill": visible.isdisjoint({"read_tool_result", "grep_tool_result"}),
        "restricted": visible.isdisjoint({
            "read_file", "write_file", "read_skill_file", "ask_user_question", "write_plan", "read_plan", "add_task",
        }),
    }


async def _compaction(mode):
    from pydantic_ai import RunContext, Tool
    from pydantic_ai import messages as pai
    from pydantic_ai_harness import DeduplicateFileReads, TieredCompaction

    from core.contracts.agent_context import AgentContext
    from core.runtime.harness_compaction import FilePageCompaction
    from core.runtime.workspace import prepare_workspace
    from test.integration.scripted_model import answer, exercise, scripted_model

    async def force(ctx: RunContext) -> str:
        """Request compaction after collecting the fixture pages."""
        ctx.request_compaction()
        return "ready"

    def file_key(call):
        if call.tool_name != "read_file":
            return None
        args = call.args_as_dict()
        if mode == "path":
            return args["path"]
        return json.dumps([args["path"], args.get("offset", 1), args.get("limit")])

    def strategy(current):
        if mode == "production":
            return current
        sliding = current.sliding
        if mode == "window":
            return sliding
        return TieredCompaction(tiers=[DeduplicateFileReads(file_key=file_key), sliding], target_tokens=30_000)

    work, memory = prepare_workspace("sandbox", "reader")
    for name in "abcd":
        lines = "".join(f"{name}LINE{i:03d}" + " useful information" * 4 + "\n" for i in range(100))
        Path(work, f"{name}.txt").write_text(lines, encoding="utf-8")
    pages = [("a", 1)] + [("a", 51), ("b", 1), ("c", 1), ("d", 1)] * 2
    actions = [
        answer(tool_calls=[{
            "name": "read_file", "id": f"read{i}", "args": {"path": f"/{name}.txt", "offset": offset, "limit": 50},
        }])
        for i, (name, offset) in enumerate(pages)
    ]
    actions.extend([answer(tool_calls=[{"name": "force", "id": "compact", "args": {}}]), answer("done")])
    steps = []
    model = scripted_model(actions, observe=lambda _, parts: steps.append(parts))
    with _override_control(FilePageCompaction, strategy):
        await exercise(model, [Tool(force)], context=AgentContext("reader", None, None, work), memory=memory)

    parts = steps[-1]
    calls = Counter(p.tool_call_id for p in parts if isinstance(p, pai.ToolCallPart))
    results = [p for p in parts if isinstance(p, pai.ToolReturnPart)]
    data = "".join(str(p.content) for p in results if p.tool_name == "read_file")
    kept = sum(marker in data for marker in ("aLINE000", "aLINE050"))
    return {
        "compacted": any(isinstance(p, pai.CompactionPart) for p in parts),
        "paired": bool(calls) and calls == Counter(p.tool_call_id for p in results),
        "calls": len(steps) == len(actions),
        "target_pages": kept,
        "read_chars": len(data),
        **({"both_pages": kept == 2} if mode in ("page", "production") else {}),
    }


async def _report(name, task, cases):
    # The optional evaluation package lives in the uv overlay only.
    evals = import_module("pydantic_evals")

    def score(ctx):
        return ctx.output

    async def replay(inputs):
        return await task(**inputs)

    dataset = evals.Dataset(
        name=name, cases=[evals.Case(name=key, inputs=inputs) for key, inputs in cases.items()], evaluators=[score],
    )
    report = await dataset.evaluate(replay, name=name, max_concurrency=1, progress=False)
    report.print(width=120, include_durations=False, include_averages=False)
    report.assert_passed()


async def main():
    await _report("Deadline", _deadline, {"ample": {"tight": False}, "tight": {"tight": True}})
    await _report("Private continuation", _resume, {
        f"{phase}/{model}": {"recovery": recovery, "switch": switch}
        for phase, recovery in (("answer", False), ("summary", True))
        for model, switch in (("same", False), ("changed", True))
    })
    await _report("Scheduled access", _scheduled, {"private": {"group": None}, "group": {"group": 33}})
    modes = ("window", "path", "page", "production")
    await _report("File evidence", _compaction, {mode: {"mode": mode} for mode in modes})


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with TemporaryDirectory(prefix="hyperbot-evals-") as folder, chdir(folder):
        config = Path.cwd() / "env.toml"
        config.write_text('config_version = 2\n[models]\nadvanced_model = "contract-model"\n', encoding="utf-8")
        os.environ.update(
            HYPERBOT_CONFIG=str(config), PYTHON_DOTENV_DISABLED="1", NICKNAME='["HyperBot"]',
            LOGFIRE_SEND_TO_LOGFIRE="false", OTEL_SDK_DISABLED="true",
            PYDANTIC_AI_NO_VERSION_CHECK="1", PYDANTIC_AI_NO_BANNER="1",
        )
        asyncio.run(main())
