"""Round three. Isolated native substitutions using locked dependencies and synthetic data."""

# ruff: noqa: S101
import asyncio
import contextlib
import json
import os
import shutil
import sys
from contextlib import asynccontextmanager
from dataclasses import replace
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pydantic_ai import Agent, ConcurrencyLimiter
from pydantic_ai.capabilities import Capability, Hooks
from pydantic_ai.messages import ToolReturnPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai_harness import FileSystem, Planning, ToolBudgets, WorkLog
from pydantic_ai_harness.work_log import InMemoryWorkLogStore

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "packages/hyperbot/src"))
from hyperbot.atlas import harness
from hyperbot.core import Denied, canonical, digest  # noqa: E402
from hyperbot.learning.harness import learning_capabilities  # noqa: E402
from hyperbot.learning.skills import Method  # noqa: E402
from hyperbot.supervisor.pool import ReviewPool  # noqa: E402
from hyperbot_ablation import (
    OWNER,
    SDK,
    AdvancedHarness,
    Atlas,
    ResearchSupervisor,
    SQLiteStore,
    allow,
    call,
    say,
)  # noqa: E402
from hyperbot_ablation_round2 import reference_skills  # noqa: E402

ROOT = SDK.parents[1]
BASE = {
    "goal": "Weekly report",
    "triggers": ["report"],
    "exclude": ["skip"],
    "inputs": "hours",
    "steps": ["total_hours"],
    "stop": "empty",
    "acceptance": "checked",
}


def file_reference(caps, methods, directory):
    """Compare the real SDK with native Skills, keeping the same permissions and consent checks."""
    library, _ = reference_skills(Path(directory), methods)
    start = next(i for i, cap in enumerate(caps) if isinstance(cap, Capability))
    remaining = [cap for cap in caps if not isinstance(cap, Capability)]
    remaining.insert(start, library)
    return remaining


async def catalog(methods, inline, revoke=False):
    checks = 0
    requests = []

    async def consent():
        nonlocal checks
        checks += 1
        if revoke and checks == 2:
            raise Denied("withdrawn")

    caps = learning_capabilities({"skills": methods}, consent)
    name = "method-" + digest(canonical(Method.model_validate(methods[0]).model_dump()))[:16]

    async def model(messages, info):
        requests.append(
            (
                sorted(t.name for t in info.function_tools),
                info.instructions,
                [
                    (p.part_kind, getattr(p, "content", None), getattr(p, "args", None))
                    for m in messages
                    for p in m.parts
                ],
            )
        )
        return call("load_capability", id=name) if len(requests) == 1 else say("done")

    with TemporaryDirectory() as directory:
        if not inline:
            caps = file_reference(caps, methods, directory)
        try:
            out = await Agent(FunctionModel(model), capabilities=caps).run("test")
            status = out.output
        except Denied:
            status = "revoked"
    return {"status": status, "checks": checks, "requests": requests}


async def skills():
    special = dict(BASE, goal="  月报: 收入\n  与成本  ", steps=["$ARGUMENTS", 'a "quote"'])
    fixtures = {
        "one": [BASE],
        "multiline": [special],
        "duplicate": [BASE, BASE],
        "multi": [BASE, special],
        "reversed": [special, BASE],
        "withdraw": [BASE],
    }
    result = {}
    for name, rows in fixtures.items():
        current, native = [await catalog(rows, mode, name == "withdraw") for mode in (False, True)]
        result[name] = {
            "equal": current == native,
            "requests": len(native["requests"]),
            "checks": native["checks"],
            "status": native["status"],
            "hidden_first": rows[0]["steps"][0] not in str(native["requests"][0]),
            "loaded": any(
                canonical(Method.model_validate(rows[0]).model_dump()) in str(value)
                for _, value, _ in native["requests"][-1][-1]
            ),
        }
        assert result[name]["hidden_first"] and result[name]["loaded"] == (name != "withdraw")
    return result


async def sdk(inline, advanced):
    """Verify the substitution through the actual SDK, with both preference and method projection."""
    seen = []

    def substitute(context):
        caps = learning_capabilities(context)
        return caps if inline else file_reference(caps, context["skills"], directory)

    async def script(messages, info):
        seen.append(
            {
                "preference": "short-answer" in str(messages),
                "body": "total_hours" in str(messages),
                "write_tools": sorted(
                    {"delete_memory", "write_memory", "write_file"} & {t.name for t in info.function_tools}
                ),
            }
        )
        if len(seen) == 1:
            return call("load_capability", id="method-" + digest(canonical(BASE))[:16])
        return say("done")

    with TemporaryDirectory() as directory, patch.object(harness, "learning_capabilities", substitute):
        async with Atlas(
            model=FunctionModel(script),
            authorize=allow,
            verifier=allow,
            advanced=AdvancedHarness() if advanced else None,
        ) as agent:
            await agent.submit(
                OWNER,
                "job",
                "report",
                context={"skills": [BASE], "preferences": [{"topic": "language", "value": "short-answer"}]},
            )
            task = await agent.tick(OWNER, "job")
            assert task.status == "completed" and seen[1]["body"] and not seen[0]["body"]
            return {"states": seen, "calls": task.calls, "status": task.status}


async def consent_guards(native, withdraw_at):
    checks, seen, reads = [], [], []

    async def check():
        checks.append(True)
        if len(checks) == withdraw_at:
            raise Denied("withdrawn")

    context = {"preferences": [{"topic": "style", "value": "short"}]}
    caps = learning_capabilities(context, None if native else check)
    if native:
        hooks = Hooks()

        @hooks.on.before_model_request
        async def before_request(ctx, request_context):
            await check()
            return request_context

        @hooks.on.before_tool_execute
        async def before_tool(ctx, *, call, tool_def, args):
            await check()
            return args

        @hooks.on.after_output_process
        async def after_output(ctx, *, output_context, output):
            await check()
            return output

        caps.append(hooks)

    async def lookup() -> str:
        reads.append(1)
        return "ok"

    async def respond(messages, info):
        seen.append(1)
        return call("lookup") if len(seen) == 1 else say("done")

    try:
        out = await Agent(FunctionModel(respond), tools=[lookup], capabilities=caps).run("test")
        status = out.output
    except Denied:
        status = "denied"
    return {"requests": len(seen), "reads": len(reads), "checks": len(checks), "status": status}


async def pool(mode):
    """Submit queued requests in a fixed order, keeping all held slots under test control."""
    total = 2
    current = ReviewPool(total=total, per_scope=1, max_queue=6)
    limiter = ConcurrencyLimiter(total, max_queued=6)
    scopes = {k: ConcurrencyLimiter(1) for k in ("a", "b", "c", "d")}

    @asynccontextmanager
    async def slot(scope, final):
        if mode == "current":
            async with current.slot(scope, final):
                yield
            return
        stack = [limiter] if mode == "global" else [scopes[scope], limiter]
        async with contextlib.AsyncExitStack() as stack_context:
            for item in stack:
                await item.acquire(scope)
                stack_context.callback(item.release)
            yield

    order = []

    async def queued(name, scope, final):
        async with slot(scope, final):
            order.append(name)

    # Both lanes are occupied. Another A is ineligible until A is released.
    async with slot("a", False):
        async with slot("d", False):
            jobs = []
            for name, scope, final in [("same_scope", "a", False), ("initial", "b", False), ("final", "c", True)]:
                jobs.append(asyncio.create_task(queued(name, scope, final)))
                await asyncio.sleep(0)
        await asyncio.wait_for(asyncio.gather(*jobs[1:]), timeout=3)
        during = order.copy()
    await asyncio.gather(*jobs)
    return {"while_a_held": during, "all": order}


def set_run_budget(turn, advanced):
    original_charge = turn.charge

    async def requests_only(kind, limit):
        if kind != "tools":
            await original_charge(kind, limit)
        else:
            await turn.check()

    turn.charge = requests_only
    # Reuse the existing advanced profile's per-tool limits.
    extend = turn.extensions

    async def with_total():
        tools, caps = await extend()
        if not advanced:
            return tools, [ToolBudgets(total=2)]
        return tools, [replace(c, total=2) if isinstance(c, ToolBudgets) else c for c in caps]

    turn.extensions = with_total


async def resumed_budget(root, native, advanced):
    """Two tool slots, consumed by a read and a question before a cold restart."""
    events = []
    states = []
    costs = []

    async def read_data(seq: int) -> str:
        events.append(seq)
        return "ok"

    async def hosted(turn):
        async def script(messages, info):
            return next(scripted)

        if native:
            set_run_budget(turn, advanced)
        result = await turn.run_agent(FunctionModel(script), "test", instructions="test", deps=None, tools=[read_data])
        return result.output if result else None

    for resume in (False, True):
        scripted = iter(
            [call("read_data", seq=2), say("done")]
            if resume
            else [call("read_data", seq=1), call("ask_user", questions=[{"id": "q", "question": "ready?"}])]
        )
        async with SQLiteStore(root) as db:
            agent = Atlas(
                storage=db,
                authorize=allow,
                verifier=allow,
                harness=hosted,
                advanced=AdvancedHarness() if advanced else None,
                tool_limit=2,
            )
            if resume:
                await agent.answer(OWNER, "job", {"q": "yes"})
            else:
                await agent.submit(OWNER, "job", "goal")
            task = await agent.tick(OWNER, "job")
            states.append(task.status)
            costs.append((await agent.trace(OWNER, "job"))["harness_usage"].get("tools", 0))
            if task.status != "waiting":
                break
    return {"status": states, "durable_tools": costs, "executed_reads": events}


async def compare_paths(workspace, transcript):
    from plugins.agent import private_sources
    from plugins.agent.private_conversation import PrivateConversation
    from utils.agents.private_turn import PrivateRun

    sources = {}
    for normalized in (False, True):
        run = PrivateRun("7")
        for action, result_part in zip(transcript[::2], transcript[1::2], strict=True):
            if action.tool_calls[0]["name"] == "read_file":
                action = action.model_copy(deep=True)
                args = action.tool_calls[0]["args"]
                path = args["path"]
                if normalized:
                    args["path"] = await workspace.realpath(path)
                one = PrivateRun("7")
                one.observe([action, result_part])
                fake = SimpleNamespace(task_id="fixture", objective="查证", run_data=one)
                fallback = AsyncMock(return_value=None)
                with patch.object(private_sources, "repair", fallback):
                    rule = {"source": "qq-run", "version": "1", "range": "fixture"}
                    evidence = await PrivateConversation.read_evidence(fake, rule)
                sources.setdefault(path, {})["canonical" if normalized else "current"] = {
                    "status": evidence["status"],
                    "repair_attempts": fallback.await_count,
                }
            run.observe([action, result_part])
        sources.setdefault("accepted_tools", {})["canonical" if normalized else "current"] = run.tool_names
    return sources


async def evidence(root):
    """Compare model-facing tool metadata, WorkLog, and QQ's private observation filter."""
    from utils.agents.harness_workspace import HarnessWorkspace
    from utils.agents.pydantic_messages import _feedback
    from utils.agents.transcript import TurnMessage

    async def find_report() -> str:
        return "internal report"

    async def query_data() -> str:
        return "external result"

    workspace = HarnessWorkspace(root / "workspace", root / "memory" / "fixture")
    workspace.skills = root / "skills"
    (workspace.skills / "name").mkdir(parents=True)
    workspace.root.mkdir()
    (workspace.skills / "name" / "SKILL.md").write_text("internal procedure", encoding="utf8")
    (workspace.root / "notes.md").write_text("task material", encoding="utf8")

    responses = iter(
        [
            call("write_plan", items=[{"content": "look"}]),
            call("read_plan"),
            call("find_report"),
            call("read_file", path="/skills/name/SKILL.md"),
            call("read_file", path="skills/name/SKILL.md"),
            call("read_file", path="./skills/name/SKILL.md"),
            call("read_file", path="/notes.md"),
            call("query_data"),
            say("done"),
        ]
    )
    defs = {}

    async def model(messages, info):
        for d in info.function_tools:
            origin = d.capability_id
            if origin and origin.startswith("<file_system:"):
                origin = "file_system"  # Omit the generated instance suffix.
            defs[d.name] = [origin, str(d.tool_kind) if d.tool_kind else None]
        return next(responses)

    log = InMemoryWorkLogStore()
    result = await Agent(
        FunctionModel(model),
        tools=[find_report, query_data],
        capabilities=[Planning(), FileSystem(), WorkLog(log, record_text=False)],
    ).run("test", conversation_id="scope", workspace=workspace)
    transcript = []
    recorded = []
    for m in result.all_messages():
        if m.kind == "response" and m.tool_calls:
            transcript.append(
                TurnMessage(
                    type="ai",
                    content="",
                    tool_calls=[
                        {"name": c.tool_name, "id": c.tool_call_id, "args": c.args_as_dict()} for c in m.tool_calls
                    ],
                )
            )
        for p in m.parts:
            if isinstance(p, ToolReturnPart):
                transcript.extend(_feedback(p))
                recorded.append(
                    [p.tool_name, *defs[p.tool_name], str(p.tool_kind) if p.tool_kind else None, p.outcome]
                )
    sources = await compare_paths(workspace, transcript)
    return {
        "definition_and_result": recorded,
        "worklog_success": [e["tool_name"] for e in await log.read("scope") if e["outcome"] == "success"],
        "qq": sources,
    }


async def permits():
    """No QQ or channel. Commit only to the synthetic supervisor's in-memory outputs."""
    from plugins.agent.private_conversation import envelope
    from utils.agent_protocol.models import AgentArtifact, AgentResponse, ConversationRef, WebCitation

    target = ConversationRef("qq", "42", "private", "alice")
    artifact = AgentArtifact("file", b"fixture", "text/plain")
    reply = AgentResponse(
        "answer", artifacts=(artifact,), citations=(WebCitation("fixture", "https://example.invalid"),)
    )
    base = envelope(target, reply)
    cases = {
        "same": base,
        "media": envelope(target, replace(reply, artifacts=(replace(artifact, data=b"changed"),))),
        "citations": envelope(target, replace(reply, citations=())),
        "recipient": envelope(replace(target, conversation_id="bob"), reply),
    }

    async def model(messages, info):
        return say(reply.text)

    async with ResearchSupervisor(authorize=allow, reviewer=lambda _: {"passed": True}) as supervisor:
        session = await supervisor.open(OWNER, {"id": "fixture", "simple": True, "text": "reply"})
        checked = await Agent(FunctionModel(model), capabilities=[session.output_guardrail()]).run("test")
        assert checked.output == reply.text
        text = await session.check(checked.output)
        assert text.allowed

        async def accepted(body, permit, name):
            try:
                await session.commit(body, permit, name)
            except Denied:
                return False
            return True

        text_only = await accepted(base, text.permit, "text")
        bound = await session.review_candidate(base)
        assert bound.allowed
        return {
            "text_guard_passed": True,
            "text_permit_for_envelope": text_only,
            "envelope_permit": {name: await accepted(body, bound.permit, name) for name, body in cases.items()},
        }


async def main(root):
    return {
        "versions": {k: version(k) for k in ("pydantic-ai-slim", "pydantic-ai-harness")},
        "skill_catalog": await skills(),
        "sdk": {
            m: {v: await sdk(v == "inline", m == "advanced") for v in ("file_reference", "inline")}
            for m in ("core", "advanced")
        },
        "consent": {m: [await consent_guards(m == "hooks", i) for i in range(5)] for m in ("current", "hooks")},
        "review_pool": {m: await pool(m) for m in ("current", "global", "layered")},
        "resumed_budget": {
            name: {
                m: await resumed_budget(root / name / m, m == "per_run", name == "advanced")
                for m in ("current", "per_run")
            }
            for name in ("core", "advanced")
        },
        "observations": await evidence(root),
        "delivery": await permits(),
    }


if __name__ == "__main__":
    os.environ["PYDANTIC_AI_NO_BANNER"] = "1"
    os.environ["PYDANTIC_AI_NO_VERSION_CHECK"] = "1"
    sys.path.insert(0, str(ROOT))
    with TemporaryDirectory() as temp:
        shutil.copyfile(ROOT / "env.toml.example", Path(temp) / "env.toml")
        with contextlib.chdir(temp), contextlib.redirect_stdout(sys.stderr):
            results = asyncio.run(main(Path(temp)))
    if "--check" in sys.argv:
        expected = json.loads((ROOT / "docs/hyperbot-convergence-round3-results.json").read_text(encoding="utf8"))
        diff = [k for k in expected.keys() | results.keys() if expected.get(k) != results.get(k)]
        if diff:
            raise SystemExit("Changed sections: " + ", ".join(sorted(diff)))
        print("Reproduced", len(results) - 1, "sections and locked versions.")
    else:
        print(json.dumps(results, indent=2, ensure_ascii=False))
