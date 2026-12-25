"""Opt-in live Atlas goal test. Run .venv/bin/python -I scripts/hyperbot_live_goals.py --live [--team | --dual].

Uses the configured model endpoints and may incur charges. All account data,
QQ receipts and owner approvals are synthetic. No QQ client is started.
"""
# ruff: noqa: E402

import asyncio
import json
import os
import re
import sys
import time
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "packages/hyperbot/src")]

from hyperbot import AccessContext, Atlas, Identity, Receipt, SQLiteStore
from hyperbot.goal_events import GoalResources
from hyperbot.goal_skills import trace
from hyperbot.goals import ReviewSchedule
from hyperbot.portfolio import Allocation, PortfolioPolicy
from pydantic_ai import UsageLimits

bot = SimpleNamespace(self_id="9217001")
user = "9217002"
a = AccessContext(identity=Identity(realm_id="qq:" + bot.self_id, actor_id=user), scope_id="private:" + user)


DUAL = "--dual" in sys.argv
TEAM = "--team" in sys.argv or DUAL
RESULTS = []


def show(stage, **info):
    if TEAM:
        RESULTS.append({"stage": stage, **info})
    print(json.dumps({"stage": stage, **info}, ensure_ascii=False), flush=True)


def check(value, reason):
    if not value:
        raise AssertionError(reason)


def authorize(access, op, details):
    return access == a


def chat_model():
    from utils.configs import EnvConfig as c
    from utils.llm_factory import chat_reasoning_kwargs, create_agent_model

    name = c.ADVAN_MODEL
    provider = c.ADVAN_MODEL_PROVIDER
    return create_agent_model(
        name,
        provider,
        hosted_web=False,
        max_retries=0,
        timeout=45,
        **chat_reasoning_kwargs(name, provider, c.ADVANCED_REASONING_EFFORT),
    )


async def create(agent, title, file):
    key = uuid4().hex[:16]
    request = (
        f"请帮我创建并启用一个长期目标，标题用「{title}」。只设一个里程碑，名称为月度收支对账。"
        f"验收标准是用一项任务只读一次 {file}，交付一张月度收支对账表，"
        "六项必填：收入合计、支出合计、按期初余额加收入减支出算出的应有期末余额、账面期末余额、差额绝对值（含0）、一致或不一致的明确结论。"
        "在对话里交付即可，不要写文件或改账。"
    )
    if DUAL:
        request += "验收标准必须明确包含“交叉核验”，要求两名 AI 分析员各自计算并交叉核验后再由 AI 独立复核。"
    await agent.submit(a, key, request, notify="none")
    t = await agent.tick(a, key)
    check(t.status == "waiting", f"create: {t.status} {t.reason[:72]}")
    (q,) = t.questions
    check(
        q.id.startswith("action_goal_") and "创建并启用" in q.question and title in q.question and file in q.question,
        "unexpected owner approval",
    )
    show("owner_preview", preview=q.question)
    await agent.answer(a, key, {q.id: "批准"})
    t = await agent.tick(a, key)
    check(t.status == "completed", f"confirm: {t.status} {t.reason[:72]}")
    (g,) = [g for g in await agent.goals.list(a) if g.title == title]
    check(
        g.status == "active" and len(g.plan.milestones) == 1 and file in g.plan.milestones[0].criterion,
        "invalid goal",
    )
    show("created", goal=g.id, title=g.title)
    return g.id


async def chat(turn):
    from plugins.agent.private_goal_tools import GoalTools
    from plugins.agent.private_goals import PrivateGoals
    from plugins.agent.private_tasks import PrivateTasks

    tasks = PrivateTasks(a, turn.host.storage, turn.host, turn.task.id)
    toolset = GoalTools(PrivateGoals(tasks))
    tools = toolset.tools(turn, True)
    result = await turn.run_agent(
        chat_model(),
        turn.task.objective,
        instructions="你是个人助理。用户明确要求创建长期目标时，一次只调用 manage_private_goal 做一项变更。保持用户给出的名称和验收标准。不需要制定额外执行计划。由系统向本人确认，恢复后根据工具回执回答，不要重复调用。",
        tools=tools,
        deps=None,
        limits=UsageLimits(request_limit=10, tool_calls_limit=16),
    )
    if turn.suspended:
        return None
    return result.output


ACCOUNTS = [
    ("北区月度收支对账", "north.txt", (1240, 237, 115, 81, 49, 1462)),
    ("南区月度收支对账", "south.txt", (2180, 361, 147, 105, 46, 2546)),
]


def ledger(row):
    return "单位为元。期初余额 {}，收入两笔 {}、{}，支出两笔 {}、{}，账面期末余额 {}。".format(*row)


def validate_output(text, row):
    opening, i, j, x, y, reported = row
    expected = opening + i + j - x - y
    delta = abs(expected - reported)
    values = {int(value) for value in re.findall(r"(?<![.\d])\d+(?!\d)", text.replace(",", ""))}
    check({i + j, x + y, expected, reported, delta} <= values, "incorrect amounts")
    conclusion = "不一致" if delta else "一致"
    check(
        re.search(r"(?<!不)(?<!是否)" + conclusion, text) and (delta or "不一致" not in text),
        "missing explicit conclusion",
    )
    return {
        "income": i + j,
        "expenses": x + y,
        "calculated": expected,
        "reported": reported,
        "difference": delta,
    }


async def due(store, key, scheduled):
    def advance(state):
        goal = state["goals"][key]
        if scheduled:
            goal["schedule"]["due"] = time.time() - 1
        check(goal["watch"]["pending"], "missing goal event")
        goal["watch"]["due"] = time.time() - 1

    await store.task_state(a.owner, advance)


async def deliver(self, text, key, *, plain=False):
    show("simulated_qq", kind=self.message["status"], length=len(text))
    return Receipt(key=key, confirmed=True, reference=key)


async def review_round(worker, store, key, scheduled):
    timer = "schedule" if scheduled else "watch"
    for attempt in range(3):
        await due(store, key, scheduled)
        await worker.run()
        g = (await store.task_state(a.owner))["goals"][key]
        if len(g["reports"]) > int(not scheduled):
            return
        check(g[timer]["failures"] > 0, "not due")
        show("retry_due", attempt=attempt + 1, failures=g[timer]["failures"])
    raise AssertionError("review retry limit")


async def account_loop(agent, store, index, skill):
    from plugins.agent.private_worker import PrivateWorker

    title, file, row = ACCOUNTS[index]
    key = await create(agent, title, file)
    await store.task_state(a.owner, lambda s: s.setdefault("desktop", {}).update({file: ledger(row)}))
    await agent.goals.schedule(a, key, ReviewSchedule(at=9 * 60))
    resources = GoalResources(read_files=[file])
    spec = PortfolioPolicy(
        allocations=[Allocation(goal_id=key, daily_tasks=1, resources=resources, cooperate=TEAM)],
        days=1,
        daily_tasks=2,
        daily_requests=32 if TEAM else 24,
        requests_per_task=16 if TEAM else 12,
    )
    binding, _ = await agent.portfolio.preview(a, spec)
    await agent.portfolio.configure(a, spec, expected=binding)
    goal, _ = await agent.goals.view(a, key)
    show("authorized", goal=key, file=file, skills=list(goal.skills))
    if skill:
        check(skill in goal.skills, "skill not recalled")
        check("north.txt" not in json.dumps(goal.skills), "leaked source")
    worker = PrivateWorker(store, bot, user, None)
    await review_round(worker, store, key, True)
    g, tasks = await agent.goals.view(a, key)
    check(g.reports and g.reports[-1].scheduled, "scheduled review did not run")
    first = g.reports[-1]
    plan = first.review.adjustment
    show(
        "scheduled_review",
        assessment=first.review.assessment,
        candidates=[c.model_dump() for c in plan.candidates],
    )
    check(len(tasks) == 1, "autonomous dispatch missing")
    (t,) = tasks.values()
    state = await store.task_state(a.owner)
    ticket = state["tasks"][t.id]["automatic"]
    check(ticket["skill_id"] == skill, "wrong or missing skill binding")
    check(ticket["resources"] == resources.model_dump(), "invalid grant")
    check(t.status == "queued", "job not queued")
    show(
        "dispatched",
        task=t.id,
        approach=ticket["approach"],
        skill=ticket["skill_id"],
        limit=ticket["limit"],
    )
    await worker.run()
    state = await store.task_state(a.owner)
    r = state["tasks"][t.id]
    task = r["task"]
    show(
        "result",
        task=t.id,
        verified=bool(r.get("goal_verified")),
        sources=[e["goal_read"]["source"] for e in task["history"] if "goal_read" in e],
        status=task["status"],
        reason=task["reason"][:96],
        operations=trace(task),
        requests=r.get("harness_usage", {}).get("requests"),
        output=task["result"],
    )
    check(task["status"] == "completed" and r.get("goal_verified"), "unverified task")
    if TEAM:
        audit = r["team_audit"]
        usage = r["harness_usage"]
        show(
            "organization", plan=r["organization"], audit=audit, requests=usage["requests"],
            roles=list(usage["model_roles"]),
        )
        check(ticket["analysts"] == (2 if DUAL else 1), "wrong team size")
        check(("specialist" in r["organization"]) == DUAL, "wrong roles")
        check(audit["as_planned"] and audit["assignments"][-1] == "复核", "unexpected handoff")
        if DUAL:
            for member in (r["organization"]["lead"], r["organization"]["specialist"]):
                check(audit["assignments"].count(member) >= 2, "missing reciprocal check")
        check(audit["reused"] == bool(skill) and audit["reviews"] >= 1, "team transfer failed")
        check(usage["requests"] >= audit["requests"] + 2 and usage["requests"] <= ticket["limit"], "unmetered calls")
        check(("team:组队" in usage["model_roles"]) == (not skill), "unexpected planner invocation")
        if skill:
            check(r["organization"] == goal.skills[skill]["organization"], "team plan changed")
            check("north.txt" not in task["result"], "source file leak")
    check(trace(task) == ["read_file"] and not r.get("effects"), "wrong operation sequence")
    check(
        [e["goal_read"]["source"] for e in task["history"] if "goal_read" in e] == ["read_files:" + file],
        "wrong inputs",
    )
    await review_round(worker, store, key, False)
    g, tasks = await agent.goals.view(a, key)
    check(
        len(g.reports) == 2 and len(tasks) == 1 and not g.accepted,
        "expected event review without duplicate work or auto acceptance",
    )
    report = g.reports[-1]
    show(
        "event_review",
        assessment=report.review.assessment,
        health=report.review.health,
        evidence=report.review.evidence,
        risks=report.review.risks,
        next_step=report.review.next_step,
    )
    check(
        any(e.task_id == t.id for e in report.events) and report.completed_tasks == 1,
        "result did not trigger review",
    )
    check(t.id in report.review.evidence, "outcome not cited")
    amounts = validate_output(task["result"], row)
    show("checked", **amounts)
    accepted = await agent.goals.accept(a, key, 1, t.id, expected=g.snapshot(tasks))
    check(accepted.ready, "milestone not ready")
    await agent.goals.manage(a, key, "complete")
    show("owner_accepted", goal=key, task=t.id)
    return key, t.id


async def distill(agent, source):
    from plugins.agent import private_goals

    book = agent.goal_skills
    for attempt in (1, 2):
        try:
            draft = await book.propose(
                a, [source], compose=private_goals.compose_method, verify=private_goals.check_method
            )
            break
        except private_goals.Unavailable:
            if attempt == 2:
                raise
            show("retry_unavailable_distillation")
    key = draft["id"]
    token, preview = await book.preview(a, key)
    show("skill_draft", **preview)
    check(
        not preview["active"] and preview["passed"] == 4 and preview["tools"] == ["read_file"],
        "draft validation",
    )
    check("north.txt" not in json.dumps(preview["method"]), "source argument leaked")
    await book.decide(a, key, activate=True, expected=token)
    show("skill_activated", skill=key)
    return key


async def scenario(agent, store):
    _, source = await account_loop(agent, store, 0, None)
    if DUAL:
        show("pass", source=source, analysts=2)
        return
    skill = await distill(agent, source)
    _, target = await account_loop(agent, store, 1, skill)
    catalog = await agent.goal_skills.catalog(a)
    (info,) = catalog["skills"]
    check(info["transfers"]["endorsed"] == 1 and info["sources"] == [source], "transfer not credited")
    report = await agent.portfolio.view(a)
    check(
        len(report["recent"]) == 2
        and report["recent"][0]["task"] == target
        and report["recent"][0]["skill_id"] == skill,
        "bad audit",
    )
    show(
        "pass",
        skill=skill,
        source=source,
        target=target,
        transfers=info["transfers"],
        usage=report["usage"],
    )


async def main():
    from plugins.agent import private_worker as jobs
    from utils.configs import EnvConfig as c

    original = jobs.DecisionLLM.structured

    async def record(self, system_prompt, user_prompt, schema, **kwargs):
        start = time.monotonic()
        result = await original(self, system_prompt, user_prompt, schema, **kwargs)
        details = {"data": result.model_dump()} if schema.__name__ in {"Method", "SkillCheck", "Review"} else {}
        show(
            "model_decision",
            model=self.model,
            schema=schema.__name__,
            seconds=round(time.monotonic() - start, 2),
            **details,
        )
        return result

    with (
        patch.object(jobs.DecisionLLM, "structured", record),
        patch.object(jobs, "get_bots", return_value={bot.self_id: bot}),
        patch.object(jobs.PrivateWorker, "_deliver", deliver),
    ):
        check(jobs.allowed(bot, user), "test QQ identity not enabled")
        show("models", chat=c.ADVAN_MODEL, decision=c.DECISION_MODEL, execution=c.BASIC_MODEL)
        # This Atlas handles the owner's creation dialogue. PrivateWorker independently
        # verifies the resulting delegated tasks with the configured decision model.
        async with (
            SQLiteStore(Path("state")) as store,
            Atlas(
                storage=store,
                authorize=authorize,
                harness=chat,
                verifier=lambda packet: bool(packet["result"]),
                request_limit=12,
                timeout=120,
            ) as agent,
        ):
            await asyncio.wait_for(scenario(agent, store), timeout=1200 if TEAM else 420)


if __name__ == "__main__":
    if sys.argv[1:] not in (["--live"], ["--live", "--team"], ["--live", "--dual"]):
        raise SystemExit("Pass --live to send the synthetic scenario to configured model providers.")
    os.environ["HYPERBOT_CONFIG"] = str(Path(os.getenv("HYPERBOT_CONFIG") or ROOT / "env.toml").resolve())
    os.environ["NICKNAME"] = '["HyperBot"]'
    os.environ["PYDANTIC_AI_NO_BANNER"] = "1"
    os.environ["PYDANTIC_AI_NO_VERSION_CHECK"] = "1"
    with TemporaryDirectory(prefix="hyperbot-live-goals-") as temp, chdir(temp):
        try:
            asyncio.run(main())
            if TEAM:
                (ROOT / "outputs").mkdir(exist_ok=True)
                name = "dual" if DUAL else "team"
                (ROOT / f"outputs/hyperbot-live-goal-{name}.json").write_text(
                    json.dumps(RESULTS, ensure_ascii=False, indent=2)
                )
        except AssertionError as exc:
            raise SystemExit(f"Goal check failed: {exc}") from None
        except Exception as exc:
            raise SystemExit(f"Live goal run stopped: {type(exc).__name__}") from None
