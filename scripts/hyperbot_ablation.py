"""Offline probes of HyperBot vs the locked host dependencies. Run in the host dev venv with -I."""

import asyncio
import json
import os
import sys
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta, timezone
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from apscheduler.triggers.cron import CronTrigger
from pydantic import ValidationError
from pydantic_ai import Agent, DeferredToolRequests, DeferredToolResults, Tool
from pydantic_ai.messages import ModelMessagesTypeAdapter, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from pydantic_ai_harness.ask_user import Question
from pydantic_ai_harness.work_log import FileWorkLogStore

SDK = Path(__file__).resolve().parents[1] / "packages" / "hyperbot"
sys.path.insert(0, str(SDK / "src"))
from hyperbot import AccessContext, AdvancedHarness, Atlas, Identity, ResearchSupervisor, Routine, SQLiteStore  # noqa: E402
from hyperbot.atlas import advanced  # noqa: E402
from hyperbot.atlas.harness import HarnessTurn  # noqa: E402
from hyperbot.atlas.models import Question as HostQuestion  # noqa: E402

OWNER = AccessContext(identity=Identity(realm_id="fixture", actor_id="alice"), scope_id="demo")


def allow(*_):
    return True


def say(text):
    return ModelResponse(parts=[TextPart(text)])


def call(name, **kwargs):
    return ModelResponse(parts=[ToolCallPart(name, kwargs)])


def calendars():
    """Compare strictly future triggers, including exact ties and fractional seconds."""
    start = datetime(2024, 2, 26, tzinfo=UTC)
    total = ties = diff = raw_diff = 0
    for offset in (-720, -210, 0, 330, 480, 840):
        tz = timezone(timedelta(minutes=offset))
        for at in (0, 480, 721, 1439):
            for weekdays in (False, True):
                rule = Routine(kind="interval", goal="demo", offset=offset, at=at, weekdays=weekdays)
                cron = CronTrigger(
                    hour=at // 60, minute=at % 60, day_of_week="mon-fri" if weekdays else "*", timezone=tz
                )
                for day in range(14):
                    for delta in (-1, -0.5, 0, 0.5, 1):
                        now = (start + timedelta(days=day, minutes=at - offset, seconds=delta)).astimezone(tz)
                        expected = rule.next_due(now.timestamp())
                        raw = cron.get_next_fire_time(None, now)
                        future = cron.get_next_fire_time(None, now + timedelta(microseconds=1))
                        total += 1
                        ties += raw == now
                        raw_diff += raw.timestamp() != expected
                        diff += future.timestamp() != expected
    return {"cases": total, "raw_mismatches": raw_diff, "exact_ties": ties, "strict_mismatches": diff}


def question_schema():
    result = {}
    for count in (0, 1, 2, 5):
        opts = [str(i) for i in range(count)]
        HostQuestion(id="q", question="Which?", options=opts)
        try:
            Question(header="q", question="Which?", options=tuple({"label": s} for s in opts))
        except ValidationError:
            result[str(count)] = False
        else:
            result[str(count)] = True
    return result


async def approval(host):
    """Count dispatches and model calls through the first approval, then replay the native input."""
    from hyperbot import ActionPolicy

    effects = []
    calls = []

    async def publish(value: str) -> str:
        effects.append(value)
        return "ok"

    async def scripted(messages, info):
        calls.append("model")
        if any(p.part_kind == "tool-return" for m in messages for p in m.parts):
            return say("done")
        return call("publish", value="sample")

    if host:

        async def hosted(turn):
            async def checked(value: str) -> str:
                return await turn.perform(
                    ActionPolicy(scope="apps", risk="external"),
                    "publish",
                    {"value": value},
                    lambda: publish(value),
                    sensitive=lambda _: False,
                )

            result = await turn.run_agent(
                FunctionModel(scripted),
                "approve",
                instructions="offline",
                deps=None,
                tools=[Tool(checked, name="publish", sequential=True)],
            )
            return result.output if result else None

        async with Atlas(authorize=allow, harness=hosted, verifier=allow) as agent:
            await agent.submit(OWNER, "job", "approve")
            first = await agent.tick(OWNER, "job")
            counts = [len(effects)]
            await agent.answer(OWNER, "job", {first.questions[0].id: "批准"})
            task = await agent.tick(OWNER, "job")
            if task.result != "done":
                raise RuntimeError("host approval did not complete")
            return {"dispatches": [*counts, len(effects)], "calls_through_completion": len(calls)}

    return await native_approval(scripted, publish, effects, calls)


async def native_approval(scripted, publish, effects, calls):
    from pydantic_ai_harness.permissions import PermissionRule, Permissions, approval_metadata

    def build():
        return Agent(
            FunctionModel(scripted),
            tools=[Tool(publish, sequential=True)],
            capabilities=[Permissions(managed_rules=[PermissionRule("ask", tools=["publish"])])],
            output_type=[str, DeferredToolRequests],
        )

    first = await build().run("approve")
    history = first.all_messages_json()
    (request,) = first.output.approvals
    counts = [len(effects)]
    through_approval = len(calls)
    for use_attestation in (False, True, True):
        before_resume = len(calls)
        metadata = {request.tool_call_id: approval_metadata("person")} if use_attestation else {}
        result = await build().run(
            message_history=ModelMessagesTypeAdapter.validate_json(history),
            deferred_tool_results=DeferredToolResults(approvals={request.tool_call_id: True}, metadata=metadata),
        )
        if result.output != "done":
            raise RuntimeError("deferred approval did not complete")
        counts.append(len(effects))
        if len(counts) == 3:
            through_approval += len(calls) - before_resume
    return {"dispatches_before_unmarked_marked_replay": counts, "calls_through_completion": through_approval}


async def no_op(*args, **kwargs):
    pass


async def interrupted_write(directory, remove_reservation):
    """Leave StepPersistence and all other advanced capabilities enabled across the restart."""
    effects = []

    async def hosted(turn):
        async def publish() -> str:
            await turn.reserve_effect("publish", {"value": "sample"})
            effects.append("sample")
            # Simulate receipt loss after dispatch.
            raise RuntimeError("response lost")

        async def scripted(messages, info):
            return call("publish")

        result = await turn.run_agent(
            FunctionModel(scripted), "run", instructions="offline", deps=None, tools=[publish]
        )
        return result.output

    states = []
    context = patch.object(HarnessTurn, "reserve_effect", no_op) if remove_reservation else nullcontext()
    with context:
        for restart in (False, True):
            async with SQLiteStore(directory) as db:
                agent = Atlas(
                    storage=db, authorize=allow, verifier=allow, harness=hosted, advanced=AdvancedHarness()
                )
                if restart:
                    await agent.resume(OWNER, "job")
                else:
                    await agent.submit(OWNER, "job", "send")
                task = await agent.tick(OWNER, "job")
                if task is None:
                    raise RuntimeError("missing write task")
                states.append(task.status)
                if task.status != "blocked":
                    raise RuntimeError(f"unexpected write result {task.status}")
                trace = await agent.trace(OWNER, "job")
    return {"dispatches": len(effects), "states": states, "unresolved": trace["recovery"].get("uncertain_calls", [])}


async def budget(remove_meter):
    async def scripted(messages, info):
        return say("done")

    outcomes = []
    async with Atlas(
        authorize=allow, model=FunctionModel(scripted), clock=lambda: 100000.0, verifier=allow, request_limit=1
    ) as agent:
        agent.daily_limit = 0 if remove_meter else 1
        for key in ("first", "second"):
            await agent.runs.schedule(OWNER, key, "one call", origin="background")
            outcomes.append((await agent.tick(OWNER, key)).status)
    return outcomes


async def logs(directory):
    record = {
        "key": "tool-1",
        "run_id": "r",
        "step": 1,
        "context": 0,
        "kind": "tool",
        "tool_name": "fetch",
        "tool_call_id": "call",
        "parent_tool_call_id": None,
        "args": '{"sample":42}',
        "outcome": "success",
        "content": "abcdef",
        "chars": 6,
        "timestamp": "2025-01-01T00:00:00Z",
    }

    async def probe(store):
        seq = [await store.append("test", record) for _ in range(2)]
        (row,) = await store.read("test")
        return {"seq": seq, "length": row["chars"], "args_retained": row["args"] is not None}

    async with SQLiteStore() as db:
        turn = SimpleNamespace(
            host=SimpleNamespace(_db=lambda a, fn=None, **kw: db.task_state(a.owner, fn, **kw)),
            a=OWNER,
            task=SimpleNamespace(id="job"),
            row={},
            advanced=advanced.AdvancedHarness(),
            check=lambda: asyncio.sleep(0),
            active=lambda state: state.setdefault("tasks", {}).setdefault("job", {}),
        )
        host = await probe(advanced.TaskLog(turn, 4))
    native = await probe(FileWorkLogStore(directory))
    return {"host": host, "native": native}


async def serialized_sizes():
    """Count serialized partition bytes, not disk writes or wall time."""
    from hyperbot.core import canonical

    result = {}
    for n in (0, 100000, 1000000):
        async with SQLiteStore() as db:
            await db.apply(
                "tasks",
                OWNER.owner,
                lambda s, n=n: s.update(tasks={"job": {"work_log": [{"content": "x" * n}]}}, meter=0),
            )
            sizes = []

            def measure(state, sizes=sizes):
                payload = canonical(state)
                sizes.append(len(payload.encode()))
                return payload

            with patch("hyperbot.storage.canonical", measure):
                for i in range(1, 11):
                    await db.task_state(OWNER.owner, lambda s, i=i: s.update(meter=i))
            result[str(n)] = sum(sizes)
    return result


async def evidence(repair):
    result = {}
    for status in ("verified", "revoked"):
        reads = []

        def reader(rule, reads=reads, status=status):
            reads.append(rule["id"])
            return {
                "source": "db",
                "version": "1",
                "range": "all",
                "status": status,
                "complete": True,
                "ref": "r",
                "summary": "42",
            }

        async with ResearchSupervisor(
            authorize=allow, readers={"count": reader}, reviewer=lambda p: {"passed": True}
        ) as host:
            session = await host.open(
                OWNER,
                {"id": "goal", "text": "how many?", "requires": ["count"]},
                [{"id": "count", "source": "db", "version": "1", "range": "all"}],
            )
            check = session.review_candidate if repair else session.check
            verdict = await check("42")
            result[status] = {"reads": len(reads), "allowed": verdict.allowed, "code": verdict.code}
    return result


async def peers(native, streaming=False):
    # Only the third variant supplies a streaming implementation to FunctionModel.
    selected = []
    replies = iter(
        [
            call("send_message", to="analyze", text="note-42"),
            call("run_workflow", code="await analyze(task='compare')"),
            call("run_workflow", code="await analyze(task='compare again')"),
            say("done"),
        ]
    )

    async def main_model(messages, info):
        return next(replies, say("done"))

    async def member(messages, info):
        selected.append("note-42" in str(messages))
        return say("checked")

    def model(fn):
        if not streaming:
            return FunctionModel(fn)

        async def stream(messages, info):
            part = (await fn(messages, info)).parts[0]
            if isinstance(part, TextPart):
                yield part.content
            else:
                yield {
                    0: DeltaToolCall(
                        name=part.tool_name, json_args=part.args_as_json_str(), tool_call_id=part.tool_call_id
                    )
                }

        return FunctionModel(fn, stream_function=stream)

    failures = []

    async def hosted(turn):
        try:
            result = await turn.run_agent(model(main_model), "test", instructions="offline", deps=None)
            return result.output
        except Exception as exc:
            failures.append(f"{type(exc).__name__}: {exc}"[:160])
            raise

    profile = AdvancedHarness(basic=model(member))
    context = patch.object(advanced, "BufferedPeers", advanced.Peers) if native else nullcontext()
    with context:
        async with Atlas(advanced=profile, authorize=allow, verifier=allow, harness=hosted) as agent:
            await agent.submit(OWNER, "peer", "test")
            task = await agent.tick(OWNER)
            return {"status": task.status, "error": failures, "seen_by_member": selected}


async def ask_user():
    from pydantic_ai_harness.ask_user import AskUser, AskUserAnswer, AskUserRequest, AskUserResponse, ask_user_result

    async def script(messages, info):
        if "Paris" in str(messages):
            return say("done")
        return call(
            "ask_user_question",
            questions=[
                {"header": "city", "question": "Which city?", "options": [{"label": "Tokyo"}, {"label": "Berlin"}]}
            ],
        )

    def build():
        return Agent(
            FunctionModel(script), capabilities=[AskUser(answerer=None)], output_type=[str, DeferredToolRequests]
        )

    first = await build().run("choose city")
    (item,) = first.output.calls
    response = AskUserResponse(answers=(AskUserAnswer(header="city", custom_answer="Paris"),))
    value = ask_user_result(AskUserRequest.from_tool_call(item), response)
    result = await build().run(
        message_history=ModelMessagesTypeAdapter.validate_json(first.all_messages_json()),
        deferred_tool_results=DeferredToolResults(calls={item.tool_call_id: value}),
    )
    return result.output == "done"


async def holdouts():
    """Compare the workflow replay loop with a Dataset using the same deterministic judge."""
    from hyperbot import Experiments, Stage, Workflow
    from pydantic_evals import Case, Dataset
    from pydantic_evals.evaluators import Evaluator

    keys = ["one", "two", "three"]

    async def hosted(turn):
        return "verified " + turn.task.objective

    async def generate(data):
        if "baseline" in data:
            raise RuntimeError("leaked holdout")
        return "wrong" if data["goal"] == "two" else "verified " + data["goal"]

    def judge(data):
        return data["baseline"] == data["result"]

    class Check(Evaluator):
        def evaluate(self, ctx):
            return judge({"baseline": ctx.expected_output, "result": ctx.output})

    async with Atlas(authorize=allow, harness=hosted, verifier=allow) as agent:
        cases = []
        spec = Workflow(name="sample", acceptance="exact", stages=[Stage(instruction="repeat")])
        for key in keys:
            await agent.runs.schedule(OWNER, key, key, origin="background")
            task = await agent.tick(OWNER, key)
            cases.append(
                Case(
                    name=key,
                    inputs={"goal": key, "materials": [], "procedure": spec.model_dump()},
                    expected_output=task.result,
                )
            )
        flow = await agent.runs.draft(OWNER, spec)
        lab = Experiments(storage=agent.storage, authorize=agent.authorize)
        rows = await lab.replay(OWNER, flow["id"], keys, generate=generate, judge=judge)
        report = await Dataset(name="holdouts", cases=cases, evaluators=[Check()]).evaluate(
            generate, max_concurrency=1, progress=False
        )
        return {
            "baseline": {r["id"]: r["passed"] for r in rows},
            "native": {c.name: c.assertions["Check"].value for c in report.cases},
        }


async def main(root):
    return {
        "versions": {p: version(p) for p in ("pydantic-ai-slim", "pydantic-ai-harness", "apscheduler")},
        "calendar": calendars(),
        "native_question_schema": question_schema(),
        "native_answer_resume": await ask_user(),
        "approval": {"baseline": await approval(True), "native": await approval(False)},
        "evals": await holdouts(),
        "write": {
            "baseline": await interrupted_write(root / "baseline", False),
            "without_reservation": await interrupted_write(root / "ablated", True),
        },
        "daily_limit": {"baseline": await budget(False), "without_daily_limit": await budget(True)},
        "work_log": await logs(root / "log"),
        "serialized_bytes": await serialized_sizes(),
        "evidence": {"baseline": await evidence(True), "without_repair": await evidence(False)},
        "peers": {
            "baseline": await peers(False),
            "native": await peers(True),
            "native_with_stream": await peers(True, True),
        },
    }


if __name__ == "__main__":
    os.environ["PYDANTIC_AI_NO_BANNER"] = "1"
    os.environ["PYDANTIC_AI_NO_VERSION_CHECK"] = "1"
    with TemporaryDirectory() as temp:
        print(json.dumps(asyncio.run(main(Path(temp))), indent=2))
