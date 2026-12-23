"""Bounded goal-local adaptation derived from the current Atlas evidence, never a second event log."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Literal

from pydantic import Field

from .core import Model

WINDOW = 24
READS = ("pages", "read_files", "read_apps")


class GoalFeedback(Model):
    rating: Literal["helpful", "neutral", "unhelpful"]
    note: str = Field(default="", max_length=300)
    source: str = Field(
        default="", max_length=1024, description="Optional exact page, file or GET alias used"
    )


def approach(candidate):
    return f"{candidate.kind}/{candidate.strategy}"


def sources(resources):
    if resources:
        for kind in READS:
            for target in getattr(resources, kind):
                yield f"{kind}:{target}"


def observations(task):
    """Use only host-recorded calls. Repeated reads of a source count once per task."""
    return {
        entry["goal_read"]["source"]: entry["goal_read"] for entry in task.history if "goal_read" in entry
    }


@dataclass
class _Stats:
    points: int = 0
    count: int = 0
    completed: int = 0
    costs: list[int] = field(default_factory=list)

    def add(self, points, success, requests=0):
        self.points += points
        self.count += 1
        self.completed += int(success)
        self.costs.append(requests if success and points > 0 else 0)

    def summary(self):
        # Two neutral observations shrink the influence of a single outcome.
        return dict(
            samples=self.count,
            successes=self.completed,
            score=round(2 * self.points / (self.count + 2), 2),
        )


def _outcomes(state, goal, tasks):
    notes = {a["id"]: a["feedback"] for a in state.get("artifacts", []) if a.get("feedback")}
    for task in tasks.values():
        row = state["tasks"][task.id]
        own = row.get("origin_goal") == goal.id
        feedback = goal.feedback.get(task.id)
        accepted = task.id in goal.accepted
        success = task.status == "completed" and bool(task.result)
        events = row.get("events", [])
        # Retiring a blocked attempt frees the queue without erasing the actual failed attempt.
        retired = task.status == "cancelled" and len(events) >= 2 and events[-2][1] == "blocked"
        if not success and not retired and task.status not in {"failed", "blocked", "expired"}:
            continue
        requests = row.get("harness_usage", {}).get("requests", 0)
        if not (feedback or accepted or (own and (success or requests))):
            continue
        ticket = row.get("automatic", {})
        method = ticket.get("approach", "tool/general" if ticket.get("resources") else "offline/general")
        points = 3 if accepted else 1 if success else -1
        if feedback:
            points = {"helpful": 3, "neutral": 0, "unhelpful": -3}[feedback.rating]
        note = feedback.note if feedback else notes.get(task.id, "") if own else ""
        at = events[-1][0] if events else task.due
        yield at, task.id, method if own else "linked", points, success, requests, feedback, note


def profile(state, goal, tasks, resources):
    if not goal.adaptive:
        return {}
    outcomes = sorted(_outcomes(state, goal, tasks), reverse=True)[:WINDOW]
    if not outcomes:
        return {}
    overall = _Stats()
    methods = defaultdict(_Stats)
    tools = defaultdict(_Stats)
    notes = []
    bindings = state.get("portfolio", {}).get("grant", {}).get("bindings", {})
    allowed = set(sources(resources))
    for _, key, method, points, success, requests, feedback, note in outcomes:
        overall.add(points, success)
        methods[method].add(points, success, requests)
        if note and len(notes) < 4:
            notes.append({"task": key, "note": note[:300]})
        if method == "linked":
            continue
        seen = observations(tasks[key])
        for source, read in seen.items():
            kind, _, target = source.partition(":")
            if source not in allowed or (kind == "read_apps" and read.get("binding") != bindings.get(target)):
                continue
            # Do not blame every input of a multi-source report for feedback on a single source.
            focused = feedback and (target == feedback.source if feedback.source else len(seen) == 1)
            value = points if focused else int(success) if read["ok"] else -1
            tools[source].add(value, read["ok"])
    costs = {}
    for method, stats in methods.items():
        recent = stats.costs[:3]
        if len(recent) == 3 and min(recent) > 0:
            costs[method] = max(recent) + 1
    return dict(
        overall=overall.summary(),
        recent=[
            dict(
                task=key,
                strategy=method,
                status=tasks[key].status,
                requests=requests,
                accepted=key in goal.accepted,
                rating=feedback.rating if feedback else None,
            )
            for _, key, method, _, _, requests, feedback, _ in outcomes[:5]
        ],
        strategies={k: v.summary() for k, v in methods.items()},
        reads={k: v.summary() for k, v in tools.items()},
        request_estimates=costs,
        notes=notes,
    )


def _preference(candidate, insights):
    strategy = insights["strategies"].get(approach(candidate), {}).get("score", 0)
    reads = [insights["reads"].get(key, {}).get("score", 0) for key in sources(candidate.resources)]
    return strategy + sum(reads) / max(1, len(reads))


def optimize(plan, insights):
    """Only compare explicitly interchangeable, read-only alternatives to the first step."""
    if not insights or len(plan.candidates) < 2:
        return plan
    first = plan.candidates[0]
    options = []
    for c in plan.candidates:
        if (
            c.kind == "user"
            or c.step != first.step
            or c.impact != first.impact
            or (c is not first and not c.alternative)
            or (c.resources and (c.resources.write_files or c.resources.post_apps))
        ):
            break
        options.append(c)
    if len(options) < 2:
        return plan
    best = max(options, key=lambda c: _preference(c, insights))
    if best is first:
        return plan
    ordered = [best, *(c for c in plan.candidates if c is not best)]
    ordered = [
        c.model_copy(update={"alternative": i != 0}) if i < len(options) else c for i, c in enumerate(ordered)
    ]
    return plan.model_copy(
        update={
            "candidates": ordered,
            "reason": "根据本目标的策略与来源记录调整同一步备选顺序。" + plan.reason[:210],
        }
    )
