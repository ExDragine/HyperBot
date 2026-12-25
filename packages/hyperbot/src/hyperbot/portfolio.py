"""Owner-approved resource allocation across goals, on the same transaction boundary as Atlas."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

from pydantic import Field, model_validator

from .atlas.coordinator import TaskComponent
from .atlas.models import AgentRun, terminal
from .core import Denied, Key, Model, Stale, check_payload, digest
from .goal_events import GoalEvent, GoalResources, GoalWatch, enqueue_event
from .goal_learning import approach, profile, sources
from .goal_skills import compatible, live_for, recall
from .goal_team import team_budget
from .goals import _active, _load, _save, _tasks, _trigger

BEIJING = timezone(timedelta(hours=8))


class Allocation(Model):
    goal_id: Key
    cooperate: bool = Field(
        default=False,
        description="Explicit opt-in to automatic team formation, one or two analysts and independent review. Read-only. Allow 4-5 requests plus one per read, one fewer for approved team reuse. Use 12-16 for follow-ups.",
    )
    weight: int = Field(default=3, ge=1, le=5)
    daily_tasks: int = Field(ge=0, le=8, description="Zero means advice only, never delegate")
    resources: GoalResources | None = Field(
        default=None,
        description="Omit for offline only. Specify exact owner-approved resources per milestone.",
    )


class PortfolioPolicy(Model):
    allocations: list[Allocation] = Field(min_length=1, max_length=16)
    days: int = Field(ge=1, le=30)
    daily_tasks: int = Field(ge=0, le=16)
    daily_requests: int = Field(default=12, ge=1, le=128)
    requests_per_task: int = Field(default=4, ge=1, le=16)

    @model_validator(mode="after")
    def unique(self):
        if len({a.goal_id for a in self.allocations}) != len(self.allocations):
            raise ValueError("duplicate goal")
        if any(a.daily_tasks > self.daily_tasks for a in self.allocations):
            raise ValueError("individual quota exceeds total")
        if any(a.resources and not a.daily_tasks for a in self.allocations):
            raise ValueError("advisory goals cannot grant resources")
        for item in self.allocations:
            if item.cooperate:
                if not item.daily_tasks or (
                    item.resources and (item.resources.write_files or item.resources.post_apps)
                ):
                    raise ValueError("goal teams require read-only delegation")
                floor = 1 + team_budget()  # Candidate reads and reusable roles are known only at dispatch.
                if min(self.requests_per_task, self.daily_requests) < floor:
                    raise ValueError("insufficient team request budget")
        return self


def _meter(portfolio, now):
    day = int((now + 28800) // 86400)
    meter = portfolio.get("meter", {})
    if meter.get("day") == day:
        return meter
    return dict(day=day, tasks={}, requests=0)


def _grant(state, owner, now):
    grant = state.get("portfolio", {}).get("grant")
    if grant and grant["owner"] == owner and now < grant["expires"]:
        return grant
    return None


def _allocation(grant, key, stage):
    if grant and grant["stages"].get(key) == stage:
        return next((item for item in grant["policy"]["allocations"] if item["goal_id"] == key), {})
    return {}


def _resources(grant, key, stage):
    if resources := _allocation(grant, key, stage).get("resources"):
        return GoalResources.model_validate(resources)
    return None


def review_grant(state, owner, goal, now):
    grant = _grant(state, owner, now)
    return dict(
        resources=_resources(grant, goal.id, goal.current),
        cooperate=_allocation(grant, goal.id, goal.current).get("cooperate", False),
    )


def _run(resources):
    return AgentRun(origin="background", economy=True, scopes=resources.scopes if resources else [])


def _bindings(policy, bindings):
    aliases = {
        alias
        for item in (policy.allocations if policy else [])
        if item.resources
        for alias in [*item.resources.read_apps, *item.resources.post_apps]
    }
    if set(bindings) != aliases or any(not isinstance(v, str) or not v for v in bindings.values()):
        raise Denied("exact connector bindings required")
    return dict(bindings)


def _fingerprint(goal, objective):
    return digest(goal.id, goal.current, " ".join(objective.casefold().split()))


def _candidate(goal, tasks, report, now, recent, allowed):
    if any(t.status not in terminal for t in tasks.values()):
        return None, "unfinished"
    if goal.offer:
        return None, "manual_preview"
    if goal.events or not report or now >= report.at + 86400:
        return None, "needs_review"
    if report.review.health == "blocked":
        return None, "blocked"
    if any(e.source.startswith("hook.") for e in report.events):
        return None, "external_evidence"
    plan = report.review.adjustment
    if not plan or not plan.candidates:
        return None, "no_candidate"
    first = plan.candidates[0]
    if first.kind == "user":
        return None, "owner_first"
    if first.resources and (not allowed or not allowed.permits(first.resources)):
        return None, "outside_grant"
    fingerprint = _fingerprint(goal, first.objective)
    if any(entry["fingerprint"] == fingerprint for entry in recent) or any(
        goal.links[t.id] == goal.current and _fingerprint(goal, t.objective) == fingerprint
        for t in tasks.values()
    ):
        return None, "duplicate"
    return first, ""


def _rank(state, owner, now):
    portfolio = state.get("portfolio", {})
    grant = _grant(state, owner, now)
    spec = grant["policy"] if grant else {}
    limits = {a["goal_id"]: a for a in spec.get("allocations", [])}
    meter = _meter(portfolio, now)
    today = datetime.fromtimestamp(now, BEIJING).date()
    recent = portfolio.get("log", [])
    rows: list[dict] = []
    for key, raw in state.get("goals", {}).items():
        if raw["status"] != "active":
            continue
        goal = _load(state, key)
        if goal.ready:
            continue
        tasks = _tasks(state, goal)
        latest = goal.latest(tasks, skills=state.get("goal_skills", {}))
        policy = limits.get(key, {})
        weight = policy.get("weight", 3)
        quota = policy.get("daily_tasks", 0)
        if not grant or grant["stages"].get(key) != goal.current:
            quota = 0
        used = meter["tasks"].get(key, 0)
        days = (datetime.fromisoformat(goal.target_date).date() - today).days if goal.target_date else None
        health = latest.review.health if latest else "unknown"
        allowed = _resources(grant, key, goal.current)
        candidate, hold = _candidate(goal, tasks, latest, now, recent, allowed)
        minimum_requests = 1
        skill = None
        if candidate and candidate.skill_id:
            skill = recall(state, owner, goal, allowed, only=candidate.skill_id).get(candidate.skill_id)
            if skill and compatible(skill, candidate):
                # Each step runs alone. The final result needs a separate request.
                minimum_requests += len(skill["tools"])
            else:
                candidate, hold = None, "skill_unavailable"
        cooperate = policy.get("cooperate", False)
        analysts, reuse_team, mutual = 0, False, False
        if cooperate and candidate:
            reads = len(list(sources(candidate.resources)))
            criterion = goal.plan.milestones[goal.current - 1].criterion
            mutual = any(
                term in criterion.casefold() for term in ("交叉核验", "交叉验证", "互查", "cross-check")
            )
            dual = (
                mutual
                or reads > 1
                or candidate.strategy == "research"
                or any(term in criterion for term in ("双人", "口径冲突", "风险评估", "高风险"))
            )
            analysts = 2 if dual else 1
            plan = skill.get("organization") if skill else None
            reuse_team = bool(plan) and ("specialist" in plan) == dual
            minimum_requests = max(minimum_requests, 1 + reads) + team_budget(analysts, reuse_team, mutual)
        insights = profile(state, goal, tasks, allowed)
        method = approach(candidate) if candidate else None
        preferred = {
            k: insights["reads"][k]["score"]
            for k in sources(candidate.resources if candidate else None)
            if k in insights.get("reads", {})
        }
        last = next((e["at"] for e in reversed(recent) if e["goal"] == key), goal.created_at)
        # Weighted fair sharing. A deadline or risk raises attention even if execution needs the owner.
        factors = dict(
            importance=10 * weight,
            urgency=0 if days is None else max(0, 35 - 5 * max(0, days)),
            risk={"blocked": 25, "at_risk": 15}.get(health, 0),
            waiting=min(20, max(0, int((now - last) / 86400)) * 2),
            impact={"high": 8, "normal": 0, "low": -5}[candidate.impact] if candidate else 0,
            outcomes=insights.get("overall", {}).get("score", 0),
        )
        rows.append(
            dict(
                goal_id=key,
                title=goal.title,
                milestone=goal.current,
                score=round(sum(factors.values()) / (1 + used), 2),
                factors=factors,
                approach=method,
                skill_id=candidate.skill_id if candidate else None,
                minimum_requests=minimum_requests,
                analysts=analysts,
                mutual=mutual,
                reuse_team=reuse_team,
                cooperate=cooperate,
                samples=insights.get("overall", {}).get("samples", 0),
                estimated_requests=insights.get("request_estimates", {}).get(method),
                read_scores=preferred,
                days_left=days,
                health=health,
                used=used,
                quota=quota,
                hold="advisory" if not quota else "goal_budget" if used >= quota else hold,
                candidate=candidate,
                snapshot=goal.snapshot(tasks),
            )
        )
    rows.sort(key=lambda row: (-row["score"], row["goal_id"]))
    return rows


def _occupied(state):
    return any(
        r.get("automatic") and r["task"]["status"] in {"queued", "running"}
        for r in state.get("tasks", {}).values()
    )


def _capacity(state, grant, now, agent, rows):
    meter = _meter(state["portfolio"], now)
    policy = grant["policy"]
    if sum(meter["tasks"].values()) >= policy["daily_tasks"]:
        return 0, "daily_tasks"
    available = policy["daily_requests"] - meter["requests"]
    host = state.get("meter", {})
    if agent.daily_limit:
        spent = host.get("requests", 0) if host.get("day") == meter["day"] else 0
        available = min(available, agent.daily_limit - spent)
    if available <= 0:
        return 0, "daily_requests"
    if _occupied(state):
        return 0, "occupied"
    if any(
        _trigger(g, now) or any(t and t.get("until", 0) > now for t in (g.get("watch"), g.get("schedule")))
        for k, g in state.get("goals", {}).items()
        if k in grant["stages"]
    ):
        return 0, "review_due"
    cap = min(available, policy["requests_per_task"], agent.request_limit)
    for item in rows:
        if not item["hold"] and item["minimum_requests"] > cap:
            item["hold"] = "skill_budget"
    ready = [r for r in rows if not r["hold"]]
    slots = min(len(ready), policy["daily_tasks"] - sum(meter["tasks"].values()))
    if slots > 1 and available < slots * cap and ready[0]["estimated_requests"]:
        resources = ready[0]["candidate"].resources
        if not resources or not (resources.write_files or resources.post_apps):
            # Leave room for each requested read and a final response, even on a new resource mix.
            floor = max(len(list(sources(resources))) + 1, ready[0]["minimum_requests"])
            cap = min(cap, max(floor, ready[0]["estimated_requests"]))
    return cap, ""


def _refresh_due(state, grant, now):
    """A goal left behind by a shared quota must not execute yesterday's outdated plan."""
    for key, stage in grant["stages"].items():
        row = state["goals"].get(key)
        if not row or row["status"] != "active" or len(row["accepted"]) + 1 != stage:
            continue
        watch = row.get("watch")
        if not watch or watch["pending"] or row.get("offer"):
            continue
        if any(state["tasks"][t]["task"]["status"] not in terminal for t in row["links"]):
            continue
        if row["reports"]:
            latest = row["reports"][-1]
            plan = latest["review"].get("adjustment")
            if not plan or not plan["candidates"] or plan["candidates"][0]["kind"] == "user":
                continue
            withdrawn = any(
                c.get("skill_id") and c["skill_id"] not in state.get("goal_skills", {})
                for c in plan["candidates"]
            )
            if not withdrawn and latest["at"] + 86400 > now:
                continue
            if any(e["source"].startswith("hook.") for e in latest["events"]):
                continue
        yield key


def _choice(state, owner, now, agent):
    grant = _grant(state, owner, now)
    if not grant:
        return None
    rows = _rank(state, owner, now)
    limit, _ = _capacity(state, grant, now, agent, rows)
    if limit:
        for item in rows:
            if not item["hold"]:
                return dict(**item, grant=grant["id"], expires=grant["expires"], limit=limit)
    return None


def authorized(state, owner, row, now):
    """Fence claims, model calls and final commits, including retries after a restart."""
    ticket = row["automatic"]
    key = row["origin_goal"]
    goal = state.get("goals", {}).get(key)
    grant = _grant(state, owner, now)
    task = row["task"]
    resources = GoalResources.model_validate(ticket["resources"]) if ticket.get("resources") else None
    allowed = _resources(grant, key, ticket["stage"])
    return bool(
        goal
        and grant
        and grant["id"] == ticket["grant"]
        and ticket.get("cooperate", False)
        == any(
            item["goal_id"] == key and item.get("cooperate", False) for item in grant["policy"]["allocations"]
        )
        and grant["stages"].get(key) == ticket["stage"]
        and (not ticket.get("skill_id") or live_for(state, owner, ticket["skill_id"], key))
        and goal["status"] == "active"
        and goal["revision"] == ticket["revision"]
        and goal["links"].get(task["id"]) == ticket["stage"]
        and goal["links"].get(task["id"]) == len(goal["accepted"]) + 1
        and goal.get("watch")
        and not any(e["task_id"] != task["id"] for e in goal["watch"]["pending"])
        and (not resources or (allowed and allowed.permits(resources)))
        and task["run"] == _run(resources).model_dump()
        and not row.get("context")
        and task["delegated"]
        and task["deadline"] <= grant["expires"]
        and digest(task["objective"]) == ticket["objective"]
    )


def charge_request(state, row, now):
    """Called inside the same transaction as the durable Harness usage counter."""
    portfolio = state["portfolio"]
    meter = _meter(portfolio, now)
    if (
        meter["requests"] >= portfolio["grant"]["policy"]["daily_requests"]
        or row["harness_usage"]["requests"] > row["automatic"]["limit"]
    ):
        raise Denied("goal request budget")
    meter["requests"] += 1
    portfolio["meter"] = meter


def _binding(state, policy, bindings):
    current = state.get("portfolio", {}).get("grant")
    views = []
    if policy:
        for allocation in policy.allocations:
            goal = _load(state, allocation.goal_id)
            _active(goal)
            views.append((goal.id, goal.snapshot(_tasks(state, goal)), goal.offer.id if goal.offer else None))
    return digest(
        current["id"] if current else None, views, policy.model_dump() if policy else None, bindings
    )


class GoalPortfolio(TaskComponent):
    def __init__(self, agent):
        super().__init__(storage=agent.storage, authorize=agent.authorize, clock=agent.clock)
        self.agent = agent

    async def preview(self, a, policy: PortfolioPolicy | None, *, bindings=None):
        await self.guard(a, "goal_read")
        if policy:
            for item in policy.allocations:
                await self.agent.goals.view(a, item.goal_id)
        state = await self._db(a)
        binding = _binding(state, policy, _bindings(policy, bindings or {}))
        goals = [_load(state, item.goal_id) for item in policy.allocations] if policy else []
        return binding, goals

    async def configure(self, a, policy: PortfolioPolicy | None, *, expected, bindings=None):
        """Replace the complete mandate. Revoking never refunds previously spent capacity."""
        spec = policy.model_dump() if policy else None
        bindings = _bindings(policy, bindings or {})
        check_payload(a, [spec, bindings])
        await self.guard(a, "portfolio_manage", policy=spec, expected=expected)

        def change(state):
            if expected != _binding(state, policy, bindings):
                raise Stale("portfolio changed")
            continuing = (
                {item.goal_id for item in policy.allocations if item.daily_tasks} if policy else set()
            )
            self._withdraw(state, continuing)
            if not policy:
                return None
            now = self.clock()
            grant: dict = dict(
                id=uuid4().hex,
                owner=a.owner,
                policy=spec,
                bindings=bindings,
                stages={},
                expires=now + policy.days * 86400,
            )
            for item in policy.allocations:
                goal = _load(state, item.goal_id)
                if not item.daily_tasks:
                    continue
                grant["stages"][goal.id] = goal.current
                raw = state["goals"][goal.id]
                if not goal.watch:
                    raw["watch"] = GoalWatch(topics=[], managed_until=grant["expires"]).model_dump()
                elif goal.watch.managed_until:
                    raw["watch"]["managed_until"] = grant["expires"]
                latest = goal.latest(_tasks(state, goal), skills=state.get("goal_skills", {}))
                # A renewed mandate may request a fresh review, never adopt a lapsed manual preview.
                if goal.events or (goal.offer and goal.offer.expires > now):
                    continue
                if (
                    item.resources
                    or goal.offer
                    or not latest
                    or not latest.review.adjustment
                    or now >= latest.at + 86400
                    or any(c.resources for c in latest.review.adjustment.candidates)
                ):
                    enqueue_event(
                        raw, GoalEvent(source="portfolio", id=grant["id"], at=now, text="initial review")
                    )
            state.setdefault("portfolio", {})["grant"] = grant
            return grant["expires"]

        return await self._db(a, change)

    def _withdraw(self, state, continuing=()):
        grant = state.get("portfolio", {}).pop("grant", None)
        if not grant:
            return
        for goal in state.get("goals", {}).values():
            watch = goal.get("watch")
            if not watch:
                continue
            if watch.get("managed_until") and goal["id"] not in continuing:
                if watch["pending"]:
                    # Dropping unassessed evidence must not make an earlier plan current again.
                    _save(state, _load(state, goal["id"]), watch=None)
                else:
                    goal["watch"] = None
            else:
                watch["pending"] = [e for e in watch["pending"] if e["source"] != "portfolio"]
        for row in state.get("tasks", {}).values():
            if row.get("automatic") and row["task"]["status"] not in terminal:
                self.agent._transition(state, row, "cancelled", "goal authorization withdrawn")

    async def view(self, a):
        await self.guard(a, "goal_read")
        state = await self._db(a, fields=("receipts",))
        now = self.clock()
        grant = _grant(state, a.owner, now)
        portfolio = state.get("portfolio", {})
        recent = list(reversed(portfolio.get("log", [])[-8:]))
        linked = {key for goal in state.get("goals", {}).values() for key in goal["links"]}
        linked.update(e["task"] for e in recent if e["task"] in state.get("tasks", {}))
        for task_id in linked:
            await self.guard(a, "inspect", task_id=task_id)
        rows = _rank(state, a.owner, now)
        limit, hold = _capacity(state, grant, now, self.agent, rows) if grant else (0, "no_grant")
        for item in rows:
            item.pop("snapshot")
            candidate = item.pop("candidate")
            item["next"] = candidate.objective[:180] if candidate else None
            item["next_resources"] = (
                candidate.resources.model_dump() if candidate and candidate.resources else None
            )
        usage = _meter(portfolio, now)
        return dict(
            policy=grant["policy"] if grant else None,
            expires=grant["expires"] if grant else None,
            authorized_milestones=grant["stages"] if grant else {},
            usage=usage,
            remaining_tasks=max(0, grant["policy"]["daily_tasks"] - sum(usage["tasks"].values()))
            if grant
            else 0,
            remaining_requests=max(0, grant["policy"]["daily_requests"] - usage["requests"]) if grant else 0,
            next_request_limit=limit,
            hold=hold,
            goals=rows,
            recent=[
                dict(
                    goal=e["goal"],
                    task=e["task"],
                    at=e["at"],
                    score=e["score"],
                    factors=e["factors"],
                    request_limit=e["limit"],
                    approach=e.get("approach"),
                    skill_id=e.get("skill_id"),
                    cooperate=e.get("cooperate", False),
                    organization=row.get("organization"),
                    team_audit=row.get("team_audit"),
                    estimated_requests=e.get("estimated_requests"),
                    resources=e.get("resources"),
                    requests=row.get("harness_usage", {}).get("requests", 0),
                    status=row.get("task", {}).get("status", "removed"),
                    effects=list(row.get("receipts", {}).values()),
                )
                for e in recent
                for row in [state.get("tasks", {}).get(e["task"], {})]
            ],
        )

    async def dispatch(self, a):
        """One slot per owner. Re-rank under the write lock after the host's asynchronous checks."""
        await self.guard(a, "goal_read")
        now = self.clock()
        selection = _choice(await self._db(a), a.owner, now, self.agent)
        if not selection:
            return None
        key = selection["goal_id"]
        state, goal, tasks = await self.agent.goals._read(a, key)
        # Another dispatcher can commit between ranking and this authorized
        # read. Its new link changes the snapshot and takes the owner's slot.
        if _occupied(state):
            return None
        if goal.snapshot(tasks) != selection["snapshot"]:
            raise Stale("changed evidence")
        task_id = uuid4().hex[:16]
        resources = selection["candidate"].resources
        requested = resources.model_dump() if resources else None
        await self.guard(
            a, "goal_dispatch", task_id=task_id, goal_id=key, grant=selection["grant"], resources=requested
        )
        row = await self.agent.prepare(
            a,
            task_id,
            selection["candidate"].objective,
            delegated=True,
            notify="all",
            deadline=min(selection["expires"], now + 86400, goal.reports[-1].at + 86400),
            run=_run(resources),
        )
        row["origin_goal"] = key

        def commit(state):
            now = self.clock()
            if selection != _choice(state, a.owner, now, self.agent):
                return None
            task = self.agent.enqueue(state, row)
            saved = _save(state, goal, links={**goal.links, task.id: goal.current})
            row["automatic"] = dict(
                grant=selection["grant"],
                stage=goal.current,
                revision=saved.revision,
                limit=selection["limit"],
                cooperate=selection["cooperate"],
                analysts=selection["analysts"],
                mutual=selection["mutual"],
                reuse_team=selection["reuse_team"],
                objective=digest(task.objective),
                resources=requested,
                approach=selection["approach"],
                rationale=selection["candidate"].reason,
                skill_id=selection["skill_id"],
                read_scores=selection["read_scores"],
            )
            portfolio = state["portfolio"]
            meter = _meter(portfolio, now)
            meter["tasks"][key] = meter["tasks"].get(key, 0) + 1
            portfolio["meter"] = meter
            entry = dict(
                goal=key,
                task=task.id,
                at=now,
                score=selection["score"],
                factors=selection["factors"],
                limit=selection["limit"],
                cooperate=selection["cooperate"],
                fingerprint=_fingerprint(goal, task.objective),
                resources=requested,
                approach=selection["approach"],
                skill_id=selection["skill_id"],
                estimated_requests=selection["estimated_requests"],
            )
            portfolio["log"] = [*portfolio.get("log", [])[-255:], entry]
            return task

        return await self._db(a, commit)

    def maintenance_due(self, state, owner):
        grant = state.get("portfolio", {}).get("grant")
        if not grant:
            return False
        now = self.clock()
        return (
            now >= grant["expires"]
            or any(_refresh_due(state, grant, now))
            or any(
                r.get("automatic")
                and r["task"]["status"] not in terminal
                and not authorized(state, owner, r, now)
                for r in state.get("tasks", {}).values()
            )
        )

    async def maintain(self, a):
        """Retire expired grants and fence work superseded by new evidence before the worker runs."""
        await self.guard(a, "goal_dispatch_check")

        def clean(state):
            grant = state.get("portfolio", {}).get("grant")
            if not grant:
                return
            now = self.clock()
            if now >= grant["expires"]:
                self._withdraw(state)
                return
            for row in state.get("tasks", {}).values():
                if (
                    row.get("automatic")
                    and row["task"]["status"] not in terminal
                    and not authorized(state, a.owner, row, now)
                ):
                    self.agent._transition(state, row, "cancelled", "goal changed")
            for key in _refresh_due(state, grant, now):
                raw = state["goals"][key]
                enqueue_event(
                    raw,
                    GoalEvent(
                        source="portfolio",
                        id=digest(grant["id"], now, key),
                        at=now,
                        text="refresh stale plan",
                    ),
                )

        await self._db(a, clean)
