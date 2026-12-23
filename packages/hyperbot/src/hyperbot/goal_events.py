"""Goal subscriptions and rolling plans. Mutations run in the owner's Atlas transaction."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, model_validator
from pydantic_ai_harness.planning import PlanItem, TaskStatus

from .atlas.models import Scope, terminal
from .atlas.routines import EventQueueFull
from .core import Key, Model, Text, digest

FileName = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,79}$")]
Alias = Annotated[str, Field(pattern=r"^[\w-]{1,40}$")]


class GoalResources(Model):
    """Exact resources for one milestone or a narrower individual action. No implicit access."""

    pages: list[Annotated[str, Field(max_length=1024, pattern=r"^https://[^\s?#@\\]+$")]] = Field(
        default_factory=list, max_length=6, description="Exact public HTTPS pages, no query or redirect"
    )
    read_files: list[FileName] = Field(default_factory=list, max_length=8)
    write_files: list[FileName] = Field(default_factory=list, max_length=8, description="Approval per write")
    read_apps: list[Alias] = Field(
        default_factory=list, max_length=6, description="Fixed GET connector aliases"
    )
    post_apps: list[Alias] = Field(default_factory=list, max_length=6, description="Approval per POST")

    @model_validator(mode="after")
    def distinct(self):
        if any(len(set(v)) != len(v) for v in self.model_dump().values()) or set(self.read_apps).intersection(
            self.post_apps
        ):
            raise ValueError("duplicate or ambiguous resource")
        if not self.scopes:
            raise ValueError("omit empty resource grants")
        return self

    @property
    def scopes(self) -> list[Scope]:
        scopes: list[Scope] = []
        if self.pages:
            scopes.append("web")
        if self.read_files or self.write_files:
            scopes.append("workspace")
        if self.read_apps or self.post_apps:
            scopes.append("apps")
        return scopes

    def permits(self, requested: GoalResources) -> bool:
        return all(set(values) <= set(getattr(self, key)) for key, values in requested.model_dump().items())


class Candidate(Model):
    step: int = Field(ge=1, le=5)
    kind: Literal["offline", "tool", "user"]
    strategy: Literal["general", "research", "draft", "verify", "summarize"] = "general"
    skill_id: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{16}$", description="Only an applicable goal skill from this review"
    )
    alternative: bool = Field(
        default=False, description="Interchangeable with the first candidate for the same step"
    )
    resources: GoalResources | None = Field(default=None, description="Required only for tool actions")
    objective: Text = Field(max_length=1200)
    reason: Text = Field(max_length=160)
    impact: Literal["high", "normal", "low"] = "normal"


class Adjustment(Model):
    relevant: bool
    reason: Text = Field(max_length=240)
    steps: list[PlanItem] = Field(max_length=5)
    candidates: list[Candidate] = Field(max_length=3)

    @model_validator(mode="after")
    def validate_plan(self):
        if self.relevant != bool(self.steps):
            raise ValueError("only relevant changes have a plan")
        ids = set()
        for item in self.steps:
            if (
                not 0 < len(item.content.strip()) <= 160
                or not 0 < len(item.id) <= 64
                or item.id in ids
                or item.parent_id
                or len(item.active_form) > 160
                or item.status not in {TaskStatus.pending, TaskStatus.blocked}
                or not set(item.depends_on) <= ids
                or len(item.depends_on) != len(set(item.depends_on))
            ):
                raise ValueError("expected ordered remaining steps with earlier dependencies")
            ids.add(item.id)
        if len({c.objective for c in self.candidates}) != len(self.candidates):
            raise ValueError("duplicate candidate")
        for c in self.candidates:
            if (c.kind == "tool") != (c.resources is not None):
                raise ValueError("only tool candidates must name resources")
            if c.step > len(self.steps):
                raise ValueError("missing candidate step")
            step = self.steps[c.step - 1]
            if c.kind != "user" and (step.depends_on or step.status == TaskStatus.blocked):
                raise ValueError("step is not ready")
        return self


class GoalEvent(Model):
    source: Key
    id: Key
    at: float
    text: Text = Field(max_length=600)
    task_id: Key | None = None
    value: float | None = None


class GoalWatch(Model):
    topics: list[Annotated[str, Field(pattern=r"^hook\.[a-zA-Z0-9_-]{1,48}$")]] = Field(max_length=8)
    managed_until: float | None = None
    pending: list[GoalEvent] = Field(default_factory=list, max_length=16)
    seen: list[str] = Field(default_factory=list, max_length=128)
    due: float = 0
    lease: str | None = None
    until: float = 0
    failures: int = 0


def enqueue_event(row, event: GoalEvent):
    watch = row.get("watch")
    if (
        not watch
        or row["status"] != "active"
        or (watch.get("managed_until") and event.at >= watch["managed_until"])
    ):
        return False
    fingerprint = digest(event.source, event.id)
    if fingerprint in watch["seen"]:
        return False
    pending = watch["pending"]
    if not pending:
        # A fixed burst window cannot be postponed indefinitely by a busy source.
        watch["due"] = max(event.at + 30, watch["due"])
    if event.task_id:
        # Keep the latest transition per task. Task state is authoritative even on overflow.
        pending[:] = [e for e in pending if e["task_id"] != event.task_id]
        if len(pending) == 16:
            pending.remove(next(e for e in pending if e["task_id"]))
    elif len(pending) >= 12:
        raise EventQueueFull("pending goal events")
    pending.append(event.model_dump())
    watch["seen"] = [*watch["seen"][-127:], fingerprint]
    row["offer"] = None
    return True


def observe_task(state, task, previous, now):
    stopped = {"waiting", "blocked", "paused"}
    resumed = previous in stopped and task["status"] == "queued"
    if not resumed and task["status"] not in terminal | stopped:
        return
    for row in state.get("goals", {}).values():
        if row.get("watch") and task["id"] in row["links"]:
            enqueue_event(
                row,
                GoalEvent(
                    source="task",
                    id=digest(task["id"], task["revision"]),
                    at=now,
                    task_id=task["id"],
                    text=task["status"],
                ),
            )


def publish_goals(state, signal, now):
    count = 0
    for row in state.get("goals", {}).values():
        if row.get("watch") and signal.topic in row["watch"]["topics"]:
            count += enqueue_event(
                row,
                GoalEvent(
                    source=signal.topic, id=signal.id, at=now, text=signal.text[:600], value=signal.value
                ),
            )
    return count
