"""Durable, owner-scoped goals. Atlas tasks remain the single source of execution evidence."""

from __future__ import annotations

import asyncio
import builtins
from datetime import date
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import Field, field_validator, model_validator

from .atlas.coordinator import TaskComponent
from .atlas.models import AgentRun, Task, terminal
from .atlas.routines import _append_notice, next_local_time
from .core import Conflict, Model, Stale, Text, check_payload, digest, invoke
from .core.lease import Lease
from .goal_events import Adjustment, GoalEvent, GoalResources, GoalWatch, enqueue_event
from .goal_learning import GoalFeedback, observations, optimize, profile
from .goal_skills import compatible, invalidate, recall


class Milestone(Model):
    name: Text = Field(max_length=80)
    criterion: Text = Field(max_length=240)


class GoalPlan(Model):
    milestones: list[Milestone] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def unique(self):
        if len({m.criterion for m in self.milestones}) != len(self.milestones):
            raise ValueError("duplicate criterion")
        return self


class GoalAssessment(Model):
    assessment: Text = Field(max_length=480)
    health: Literal["on_track", "at_risk", "blocked", "unknown"] = "unknown"
    risks: list[Annotated[Text, Field(max_length=160)]] = Field(default_factory=list, max_length=5)
    evidence: list[Annotated[Text, Field(max_length=160)]] = Field(default_factory=list, max_length=5)
    next_step: str = Field(default="", max_length=240)
    # Empty when the next step belongs to the user, or no work is justified.
    action: str = Field(default="", max_length=1200)


class GoalReview(GoalAssessment):
    adjustment: Adjustment | None = None


class GoalReplan(GoalReview):
    adjustment: Adjustment


class ReviewSchedule(Model):
    at: int = Field(ge=0, lt=1440)
    weekday: int | None = Field(default=None, ge=0, le=6)
    offset: int = Field(default=480, ge=-720, le=840)

    def next_due(self, now):
        return next_local_time(now, self.at, self.offset, weekday=self.weekday)


class ReviewTimer(ReviewSchedule):
    due: float
    lease: str | None = None
    until: float = 0
    failures: int = 0


class ReviewRecord(Model):
    at: float
    milestone: int
    scheduled: bool
    completed_tasks: int
    snapshot: str
    review: GoalReview
    events: list[GoalEvent] = Field(default_factory=list, max_length=16)


class Offer(Model):
    id: str
    snapshot: str
    expires: float
    objective: Text


class PersonalGoal(Model):
    # A view of the active grant for review only. Never persist a second authority on the goal.
    resources: GoalResources | None = Field(default=None, exclude=True)
    cooperate: bool = Field(default=False, exclude=True)
    insights: dict = Field(default_factory=dict, exclude=True)
    skills: dict = Field(default_factory=dict, exclude=True)
    adaptive: bool = True
    feedback: dict[str, GoalFeedback] = Field(default_factory=dict)
    id: str
    title: Text = Field(max_length=300)
    plan: GoalPlan
    created_at: float
    target_date: str | None = None
    status: Literal["draft", "active", "paused", "completed"] = "draft"
    revision: int = 1
    # One-based milestone numbers. Completion of a task never grants acceptance.
    links: dict[str, int] = Field(default_factory=dict)
    accepted: list[str] = Field(default_factory=list)
    offer: Offer | None = None
    assessment: str = ""
    schedule: ReviewTimer | None = None
    watch: GoalWatch | None = None
    reports: list[ReviewRecord] = Field(default_factory=list, max_length=6)

    @field_validator("target_date")
    @classmethod
    def calendar_date(cls, value):
        if value is not None and date.fromisoformat(value).isoformat() != value:
            raise ValueError("expected YYYY-MM-DD")
        return value

    @property
    def current(self):
        return len(self.accepted) + 1

    @property
    def ready(self):
        return len(self.accepted) == len(self.plan.milestones)

    @property
    def events(self):
        return self.watch.pending if self.watch else []

    @property
    def can_ignore(self):
        return bool(
            self.watch
            and self.watch.lease
            and self.events
            and all(e.source.startswith("hook.") for e in self.events)
        )

    def latest(self, tasks, *, skills=None):
        if self.reports and self.reports[-1].snapshot == _snapshot(self, tasks):
            latest = self.reports[-1]
            if not _missing_skill(latest.review, self.skills if skills is None else skills):
                return latest
        return None

    def snapshot(self, tasks):
        """Bind a deferred owner decision to this goal, its pending events and the linked work."""
        return _snapshot(self, tasks)


def _load(state, key, expected=None):
    goal = PersonalGoal.model_validate(state.get("goals", {})[key])
    if expected is not None and expected != goal.snapshot(_tasks(state, goal)):
        raise Stale("goal changed after preview")
    return goal


def _save(state, goal, **changes):
    data = goal.model_dump()
    data.update(revision=goal.revision + 1, offer=None, assessment="")
    data.update(changes)
    updated = PersonalGoal.model_validate(data)
    state["goals"][goal.id] = updated.model_dump()
    return updated


def _tasks(state, goal):
    return {key: Task.model_validate(state["tasks"][key]["task"]) for key in goal.links}


def _snapshot(goal, tasks, *, settled=False):
    # A late model response or approval cannot outlive a change to linked work.
    base = digest(goal.revision, sorted((k, t.revision, t.status) for k, t in tasks.items()))
    if not settled and goal.events:
        return digest(base, [(e.source, e.id) for e in goal.events])
    return base


def _missing_skill(review, skills):
    return bool(
        review.adjustment
        and any(c.skill_id and c.skill_id not in skills for c in review.adjustment.candidates)
    )


def review_current(state, message):
    row = state.get("goals", {}).get(message["task"])
    if (
        not row
        or not (row.get("schedule") or row.get("watch"))
        or row["status"] != "active"
        or row["revision"] != message["revision"]
    ):
        return False
    goal = PersonalGoal.model_validate(row)
    return goal.latest(_tasks(state, goal), skills=state.get("goal_skills", {})) is not None


def _trigger(row, now):
    if row["status"] != "active" or (row.get("offer") and row["offer"]["expires"] > now):
        return None
    timer, watch = row.get("schedule"), row.get("watch")
    if any(t and t["until"] > now for t in (timer, watch)):
        return None
    if timer and timer["due"] <= now:
        return "schedule"
    if (
        watch
        and watch["pending"]
        and watch["due"] <= now
        and (not watch.get("managed_until") or now < watch["managed_until"])
    ):
        return "watch"
    return None


async def _assess(a, goal, tasks, evaluate):
    result = await invoke(evaluate, goal, tasks)
    review = GoalReview.model_validate(result.model_dump() if isinstance(result, GoalAssessment) else result)
    check_payload(a, review.model_dump())
    if not set(review.evidence) <= tasks.keys():
        raise Conflict("unlinked evidence")
    if bool(goal.watch) != bool(review.adjustment):
        raise Conflict("unexpected review format")
    if review.adjustment:
        if any(
            c.skill_id and not compatible(goal.skills.get(c.skill_id), c)
            for c in review.adjustment.candidates
        ):
            raise Conflict("skill not available to this action")
        if any(
            c.resources and (not goal.resources or not goal.resources.permits(c.resources))
            for c in review.adjustment.candidates
        ):
            raise Conflict("candidate outside approved resources")
        plan = optimize(review.adjustment, goal.insights)
        review = review.model_copy(update={"action": "", "adjustment": plan})
    if any(t.status not in terminal for t in tasks.values()):
        review = review.model_copy(update={"action": ""})
        if plan := review.adjustment:
            safe = plan.model_copy(update={"candidates": [c for c in plan.candidates if c.kind == "user"]})
            review = review.model_copy(update={"adjustment": safe})
    return review


def _record(state, goal, tasks, review, now, *, scheduled):
    if review.adjustment and not review.adjustment.relevant:
        raise Conflict("missing active plan")
    if _missing_skill(review, state.get("goal_skills", {})):
        raise Stale("skill withdrawn during review")
    snapshot = _snapshot(goal.model_copy(update={"revision": goal.revision + 1}), tasks, settled=True)
    record = ReviewRecord(
        at=now,
        milestone=goal.current,
        scheduled=scheduled,
        snapshot=snapshot,
        review=review,
        events=goal.events,
        completed_tasks=sum(t.status == "completed" for t in tasks.values()),
    )
    changes = {}
    if goal.watch and goal.events:
        changes["watch"] = _settled(goal.watch, now)
    if scheduled and goal.schedule and goal.schedule.due <= now:
        timer = goal.schedule
        changes["schedule"] = timer.model_copy(
            update=dict(due=timer.next_due(now), lease=None, until=0, failures=0)
        )
    saved = _save(state, goal, assessment=review.assessment, reports=[*goal.reports[-5:], record], **changes)
    # Reporting that a task needs help must not cancel it before its owner can respond.
    for task in tasks.values():
        if task.status not in {"waiting", "blocked", "paused"}:
            continue
        row = state["tasks"][task.id]
        ticket = row.get("automatic")
        if (
            ticket
            and row["origin_goal"] == goal.id
            and ticket["revision"] == goal.revision
            and all(e.source == "task" and e.task_id == task.id for e in goal.events)
        ):
            ticket["revision"] = saved.revision
    return saved


def _settled(watch, now):
    return watch.model_copy(update=dict(pending=[], due=now + 900, failures=0, lease=None, until=0))


def _offer(state, goal, tasks, objective, now):
    offer = Offer(
        id=uuid4().hex[:16], snapshot=_snapshot(goal, tasks), expires=now + 600, objective=objective.strip()
    )
    state["goals"][goal.id]["offer"] = offer.model_dump()
    return offer


def _active(goal):
    if goal.status != "active" or goal.ready:
        raise Conflict("no active milestone")


def _available(goal, tasks):
    _active(goal)
    if any(t.status not in terminal for t in tasks.values()):
        raise Conflict("unfinished work")


def _clear_reviews(state, key, owner):
    kept = []
    for message in state.get("messages", []):
        if message["status"] == "goal_review" and message["task"] == key:
            state.get("outbox", {}).pop(digest("tasks", owner, message["id"]), None)
        else:
            kept.append(message)
    state["messages"] = kept


def forget_task(state, task_id, owner):
    """Removing accepted evidence invalidates it and all dependent milestones."""
    for key, row in state.get("goals", {}).items():
        if task_id not in row["links"]:
            continue
        invalidate(state, key, task_id)
        goal = _load(state, key)
        links = dict(goal.links)
        del links[task_id]
        accepted, status = goal.accepted, goal.status
        if task_id in accepted:
            state.get("portfolio", {}).get("grant", {}).get("stages", {}).pop(key, None)
            accepted = accepted[: accepted.index(task_id)]
            if status == "completed":
                status = "paused"
        # Even reports without an explicit citation can contain derived material.
        watch = goal.watch
        if watch:
            watch = watch.model_copy(update={"pending": [e for e in goal.events if e.task_id != task_id]})
        feedback = {k: v for k, v in goal.feedback.items() if k != task_id}
        _save(
            state,
            goal,
            links=links,
            accepted=accepted,
            status=status,
            reports=[],
            watch=watch,
            feedback=feedback,
        )
        _clear_reviews(state, key, owner)


def _reevaluate(state, goal, now, task_id=None, **changes):
    updated = _save(state, goal, **changes)
    if updated.watch and updated.status == "active" and not updated.ready:
        enqueue_event(
            state["goals"][goal.id],
            GoalEvent(
                source="feedback",
                id=str(updated.revision),
                at=now,
                task_id=task_id,
                text="review preferences updated",
            ),
        )
    return _load(state, goal.id)


def artifact_feedback_changed(state, task_id, now):
    key = state.get("tasks", {}).get(task_id, {}).get("origin_goal")
    if key in state.get("goals", {}):
        invalidate(state, key, task_id)
        goal = _load(state, key)
        if goal.adaptive and task_id in goal.links and task_id not in goal.feedback:
            _reevaluate(state, goal, now, task_id)


class GoalManager(TaskComponent):
    def __init__(self, agent):
        super().__init__(storage=agent.storage, authorize=agent.authorize, clock=agent.clock)
        self.agent = agent

    async def list(self, a):
        await self.guard(a, "goal_read")
        state = await self._db(a)
        return sorted((_load(state, k) for k in state.get("goals", {})), key=lambda g: -g.created_at)

    async def _read(self, a, key):
        """Read a fresh, authorized snapshot without generating planning suggestions."""
        await self.guard(a, "goal_read", goal_id=key)
        state = await self._db(a)
        goal = _load(state, key)
        for task_id in goal.links:
            await self.guard(a, "inspect", task_id=task_id)
        return state, goal, _tasks(state, goal)

    async def view(self, a, key):
        from .portfolio import review_grant

        state, goal, tasks = await self._read(a, key)
        goal = goal.model_copy(update=review_grant(state, a.owner, goal, self.clock()))
        insights = profile(state, goal, tasks, goal.resources)
        skills = recall(state, a.owner, goal, goal.resources)
        return goal.model_copy(update={"insights": insights, "skills": skills}), tasks

    async def feedback(self, a, key, task_id, value: GoalFeedback | None, *, expected=None):
        """One replaceable owner assessment per linked outcome. No implicit acceptance or authorization."""
        await self.guard(a, "goal_manage", goal_id=key, operation="feedback", task_id=task_id)
        await self.guard(a, "inspect", task_id=task_id)
        check_payload(a, value.model_dump() if value else None)

        def change(state):
            goal = _load(state, key, expected)
            task = _tasks(state, goal).get(task_id)
            if not task or task.status not in {"completed", "failed", "expired"}:
                raise Conflict("feedback requires a settled linked task")
            if (
                value
                and value.source
                and not any(source.partition(":")[2] == value.source for source in observations(task))
            ):
                raise Conflict("feedback source was not used")
            if goal.feedback.get(task_id) == value:
                return goal
            invalidate(state, key, task_id)
            ratings = dict(goal.feedback)
            if value:
                ratings[task_id] = value
            else:
                del ratings[task_id]
            return _reevaluate(state, goal, self.clock(), task_id, feedback=ratings)

        return await self._db(a, change)

    async def adapt(self, a, key, enabled: bool, *, expected=None):
        await self.guard(a, "goal_manage", goal_id=key, operation="adapt", enabled=enabled)

        def change(state):
            goal = _load(state, key, expected)
            if goal.adaptive == enabled:
                return goal
            if not enabled:
                invalidate(state, key)
            return _reevaluate(state, goal, self.clock(), adaptive=enabled)

        return await self._db(a, change)

    async def draft(self, a, title, plan: GoalPlan, *, target_date=None):
        await self.guard(a, "goal_manage")
        goal = PersonalGoal(
            id=uuid4().hex[:12], title=title, plan=plan, created_at=self.clock(), target_date=target_date
        )
        check_payload(a, goal.model_dump())

        def create(state):
            goals = state.setdefault("goals", {})
            if goal.id in goals or len(goals) >= 64:
                raise Conflict("goal capacity")
            goals[goal.id] = goal.model_dump()
            return goal

        return await self._db(a, create)

    def _hold(self, state, goal, pause):
        # Manually linked tasks have their own lifecycle. Never resume a user's manual pause.
        for key in goal.links:
            row = state["tasks"][key]
            task = row["task"]
            if row.get("origin_goal") != goal.id or task["status"] in terminal:
                continue
            if pause and task["status"] in {"queued", "running", "waiting"}:
                row["held"] = True
                self.agent._transition(state, row, "paused")
            elif not pause and row.pop("held", False):
                self.agent._transition(state, row, "waiting" if task["questions"] else "queued")

    async def manage(self, a, key, operation, *, expected=None):
        await self.guard(a, "goal_manage", goal_id=key, operation=operation)

        def change(state):
            goal = _load(state, key, expected)
            if operation == "delete" and not any(
                t.status not in terminal for t in _tasks(state, goal).values()
            ):
                invalidate(state, key)
                del state["goals"][key]
                _clear_reviews(state, key, a.owner)
                return None
            if operation == "confirm" and goal.status == "draft":
                return _save(state, goal, status="active")
            if operation == "complete" and goal.status == "active" and goal.ready:
                return _save(state, goal, status="completed")
            if (operation, goal.status) in {("pause", "active"), ("resume", "paused")}:
                self._hold(state, goal, operation == "pause")
                timer = goal.schedule
                if timer:
                    timer = timer.model_copy(
                        update=dict(due=timer.next_due(self.clock()), lease=None, until=0)
                    )
                watch = goal.watch.model_copy(update=dict(lease=None, until=0)) if goal.watch else None
                return _save(
                    state,
                    goal,
                    status="paused" if operation == "pause" else "active",
                    schedule=timer,
                    watch=watch,
                )
            raise Conflict("goal transition")

        return await self._db(a, change)

    async def link(self, a, key, task_id, *, expected=None):
        await self.guard(a, "goal_manage", goal_id=key, task_id=task_id)
        await self.guard(a, "inspect", task_id=task_id)

        def attach(state):
            goal = _load(state, key, expected)
            _active(goal)
            if task_id not in state.get("tasks", {}) or task_id in goal.links:
                raise Conflict("invalid task link")
            _save(state, goal, links={**goal.links, task_id: goal.current})
            if goal.watch:
                enqueue_event(
                    state["goals"][key],
                    GoalEvent(
                        source="link",
                        id=task_id,
                        at=self.clock(),
                        task_id=task_id,
                        text=state["tasks"][task_id]["task"]["status"],
                    ),
                )
            return _load(state, key)

        return await self._db(a, attach)

    async def accept(self, a, key, number, task_id, *, expected=None):
        """Explicit owner sign-off on a specific outcome backed by a completed task."""
        await self.guard(a, "goal_manage", goal_id=key, task_id=task_id, milestone=number)
        await self.guard(a, "inspect", task_id=task_id)

        def sign(state):
            goal = _load(state, key, expected)
            tasks = _tasks(state, goal)
            _available(goal, tasks)
            if number != goal.current or goal.links.get(task_id) != number:
                raise Conflict("wrong milestone")
            if tasks[task_id].status != "completed" or not tasks[task_id].result:
                raise Conflict("missing evidence")
            accepted = [*goal.accepted, task_id]
            state.get("portfolio", {}).get("grant", {}).get("stages", {}).pop(key, None)
            if len(accepted) == len(goal.plan.milestones):
                return _save(state, goal, accepted=accepted, schedule=None, watch=None)
            if goal.watch and goal.watch.managed_until:
                return _save(state, goal, accepted=accepted, watch=None)
            _save(state, goal, accepted=accepted)
            if goal.watch:
                enqueue_event(
                    state["goals"][key],
                    GoalEvent(
                        source="accept",
                        id=task_id,
                        at=self.clock(),
                        task_id=task_id,
                        text=f"accepted milestone {number}",
                    ),
                )
            return _load(state, key)

        return await self._db(a, sign)

    async def review(self, a, key, evaluate, *, reuse=False):
        await self.guard(a, "goal_manage", goal_id=key, operation="review")
        goal, tasks = await self.view(a, key)
        _active(goal)
        snapshot = _snapshot(goal, tasks)
        latest = goal.latest(tasks)
        cached = (
            reuse
            and latest
            and (latest.scheduled or latest.review.adjustment)
            and self.clock() < latest.at + 86400
        )
        review = latest.review if cached and latest else await _assess(a, goal, tasks, evaluate)
        check_payload(a, review.model_dump())
        await self.guard(a, "goal_manage", goal_id=key, operation="review")

        def propose(state):
            current = _load(state, key)
            if _snapshot(current, _tasks(state, current)) != snapshot or _missing_skill(
                review, state.get("goal_skills", {})
            ):
                raise Stale("goal changed")
            if not cached:
                current = _record(state, current, tasks, review, self.clock(), scheduled=False)
            elif current.offer and current.offer.expires > self.clock():
                return review, current.offer
            if review.action.strip():
                return review, _offer(state, current, tasks, review.action, self.clock())
            return review, None

        return await self._db(a, propose)

    async def watch(self, a, key, topics: builtins.list[str] | None, *, expected=None):
        """Opt in to linked task changes and owner updates, optionally including exact hook topics."""
        await self.guard(a, "goal_manage", goal_id=key, operation="watch", topics=topics)
        spec = GoalWatch(topics=list(dict.fromkeys(topics))) if topics is not None else None
        check_payload(a, topics)

        def change(state):
            goal = _load(state, key, expected)
            if not spec:
                state.get("portfolio", {}).get("grant", {}).get("stages", {}).pop(key, None)
            if spec:
                _active(goal)
                if goal.watch:
                    if goal.watch.topics == spec.topics and not goal.watch.managed_until:
                        return goal
                    pending = [
                        e for e in goal.events if not e.source.startswith("hook.") or e.source in spec.topics
                    ]
                    updated = goal.watch.model_copy(
                        update=dict(
                            topics=spec.topics, pending=pending, lease=None, until=0, managed_until=None
                        )
                    )
                    return _save(state, goal, watch=updated)
            return _save(state, goal, watch=spec)

        return await self._db(a, change)

    async def update(self, a, key, event_id, text, *, expected=None):
        await self.guard(a, "goal_manage", goal_id=key, operation="update")
        event = GoalEvent(source="owner", id=event_id, text=text, at=self.clock())
        check_payload(a, event.model_dump())

        def append(state):
            goal = _load(state, key, expected)
            _active(goal)
            if not goal.watch:
                raise Conflict("watch disabled")
            return enqueue_event(state["goals"][key], event)

        return await self._db(a, append)

    async def choose(self, a, key, revision, number):
        """Preview one candidate from the exact plan shown to the owner, without granting execution."""
        await self.guard(a, "goal_manage", goal_id=key, operation="choose", revision=revision, number=number)
        await self.view(a, key)

        def select(state):
            goal = _load(state, key)
            tasks = _tasks(state, goal)
            latest = goal.latest(tasks, skills=state.get("goal_skills", {}))
            plan = latest.review.adjustment if latest else None
            if not latest or not plan or goal.revision != revision or self.clock() >= latest.at + 86400:
                raise Stale("plan changed")
            _available(goal, tasks)
            if (
                not 1 <= number <= len(plan.candidates)
                or plan.candidates[number - 1].kind != "offline"
                or plan.candidates[number - 1].skill_id
            ):
                raise Conflict("not an offline candidate")
            objective = plan.candidates[number - 1].objective
            check_payload(a, objective)
            return _offer(state, goal, tasks, objective, self.clock())

        return await self._db(a, select)

    async def schedule(self, a, key, spec: ReviewSchedule | None, *, expected=None):
        """Explicit owner opt-in for recurring read-only evaluations, independent of task grants."""
        await self.guard(
            a, "goal_manage", goal_id=key, operation="schedule", spec=spec.model_dump() if spec else None
        )

        def change(state):
            goal = _load(state, key, expected)
            timer = None
            if spec is not None:
                _active(goal)
                timer = ReviewTimer(
                    at=spec.at, weekday=spec.weekday, offset=spec.offset, due=spec.next_due(self.clock())
                )
            return _save(state, goal, schedule=timer)

        return await self._db(a, change)

    def due(self, state):
        now = self.clock()
        return any(_trigger(g, now) for g in state.get("goals", {}).values())

    async def tick(self, a, evaluate, render):
        """Claim one due review. Commit its report, next due time and notification together."""
        await self.guard(a, "goal_read")
        state = await self._db(a)
        now = self.clock()
        due = [
            (g[kind]["due"], g["id"], kind)
            for g in state.get("goals", {}).values()
            if (kind := _trigger(g, now))
        ]
        if not due:
            return None
        _, key, kind = min(due)
        await self.guard(a, "goal_review", goal_id=key)
        lease = Lease(self.clock, 120)

        def claim(state):
            row = state.get("goals", {}).get(key)
            if not row or _trigger(row, self.clock()) != kind:
                return False
            lease.claim(row[kind])
            return True

        if not await self._db(a, claim):
            return None

        def current(state):
            row = state.get("goals", {}).get(key)
            if not row or row["status"] != "active" or not row.get(kind):
                raise Stale("review withdrawn")
            return lease.active(row[kind], key)

        def failed(state):
            timer = current(state)
            timer["failures"] += 1
            retry = min(3600, 300 * timer["failures"])
            timer.update(lease=None, until=0, due=self.clock() + retry)
            if timer["failures"] >= 3:
                timer["due"] = (
                    ReviewTimer.model_validate(timer).next_due(self.clock())
                    if kind == "schedule"
                    else self.clock() + 86400
                )

        try:
            goal, tasks = await self.view(a, key)
            claimed = getattr(goal, kind)
            if not claimed or claimed.lease != lease.token:
                raise Stale("review replaced")
            snapshot = _snapshot(goal, tasks)
            async with asyncio.timeout(90):
                review = await _assess(a, goal, tasks, evaluate)
                ignore = review.adjustment is not None and not review.adjustment.relevant
                if ignore and (kind != "watch" or not goal.can_ignore):
                    raise Conflict("missing plan for owner or task change")
                body = "" if ignore else await invoke(render, goal, review)
            if not ignore and (not isinstance(body, str) or not body.strip() or len(body) > 4096):
                raise Conflict("invalid review notice")
            check_payload(a, body)
            await self.guard(a, "goal_review", goal_id=key)
        except Exception:
            await self._db(a, failed)
            raise

        def commit(state):
            timer = current(state)
            latest = _load(state, key)
            if (
                _snapshot(latest, _tasks(state, latest)) != snapshot
                or latest.offer != goal.offer
                or _missing_skill(review, state.get("goal_skills", {}))
            ):
                timer.update(lease=None, until=0, due=self.clock() + 60)
                return None
            now = self.clock()
            if ignore:
                state["goals"][key]["watch"] = _settled(latest.watch, now).model_dump()
                return None
            calendar_due = bool(latest.schedule and latest.schedule.due <= now)
            saved = _record(state, latest, tasks, review, now, scheduled=calendar_due)
            _append_notice(
                state,
                a.owner,
                dict(
                    id=uuid4().hex,
                    task=key,
                    status="goal_review",
                    revision=saved.revision,
                    body=body,
                    due=now,
                    read=False,
                    sent=False,
                ),
            )
            return saved.reports[-1]

        return await self._db(a, commit)

    def _pending(self, state, key, offer_id):
        goal = _load(state, key)
        tasks = _tasks(state, goal)
        _available(goal, tasks)
        offer = goal.offer
        if (
            not offer
            or offer.id != offer_id
            or offer.expires <= self.clock()
            or offer.snapshot != _snapshot(goal, tasks)
        ):
            raise Stale("no valid proposal")
        return goal, offer

    async def execute(self, a, key, offer_id):
        """Consume the exact proposal and enqueue one offline Atlas run in the same transaction."""
        await self.guard(a, "goal_manage", goal_id=key, offer_id=offer_id)
        _, offer = self._pending(await self._db(a), key, offer_id)
        row = await self.agent.prepare(
            a,
            offer.id,
            offer.objective,
            delegated=True,
            deadline=self.clock() + 86400,
            notify="all",
            run=AgentRun(origin="background"),
        )
        row["origin_goal"] = key

        def commit(state):
            current, _ = self._pending(state, key, offer_id)
            task = self.agent.enqueue(state, row)
            _save(state, current, links={**current.links, task.id: current.current})
            return task

        return await self._db(a, commit)
