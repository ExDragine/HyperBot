from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field, TypeAdapter, model_validator

from ..core import Key, Model, Text


class Job(Model):
    member: Key
    task: Text


class Question(Model):
    id: Key
    question: Text
    options: list[str] = Field(default_factory=list)


class Plan(Model):
    kind: Literal["plan"]
    steps: list[Text] = Field(min_length=1, max_length=64)


class Advance(Model):
    kind: Literal["advance"]
    note: Text


class Ask(Model):
    kind: Literal["ask"]
    questions: list[Question] = Field(min_length=1, max_length=3)


class Read(Model):
    kind: Literal["read"]
    tool: Key
    arguments: dict[str, Any] = Field(default_factory=dict)
    reason: Text


class Delegate(Model):
    kind: Literal["delegate"]
    jobs: list[Job] = Field(min_length=1, max_length=4)


class Blocked(Model):
    kind: Literal["blocked"]
    reason: Text


class Finish(Model):
    kind: Literal["finish"]
    result: Text


Step = Annotated[Plan | Advance | Ask | Read | Delegate | Blocked | Finish, Field(discriminator="kind")]
step_adapter = TypeAdapter(Step)


class Decision(Model):
    decision: Literal["ignore", "needs_person", "run"]
    reason: Text
    action: Read | None = None

    @model_validator(mode="after")
    def require_read(self):
        if self.decision == "run" and self.action is None:
            raise ValueError("missing action")
        return self


class ToolReceipt(Model):
    key: Key
    status: Literal["succeeded", "failed"]
    summary: Text


Scope = Literal[
    "web",
    "skills",
    "workspace",
    "memory",
    "media",
    "platform",
    "mcp",
    "team",
    "computer",
    "apps",
    "library",
    "code",
]


class AgentRun(Model):
    scopes: list[Scope] = Field(default_factory=list, max_length=12)
    caller: str = ""
    economy: bool = False
    origin: Literal["chat", "background", "routine", "handoff", "workflow", "initiative"]
    project: str = Field(default="", max_length=80)
    bot: str = Field(default="", max_length=80)
    binding: str = ""
    routine: str = ""
    workflow: str = ""
    parent: str = ""
    source: str = Field(default="", max_length=1024)
    event: str = ""
    evidence: str = Field(default="", max_length=12000)
    previous: str = Field(default="", max_length=12000)
    summary: str = Field(default="", max_length=1600)
    quote: str = Field(default="", max_length=300)


class Task(Model):
    run: AgentRun | None = None
    id: Key
    objective: Text
    status: Literal[
        "queued", "running", "waiting", "blocked", "paused", "completed", "cancelled", "expired", "failed"
    ]
    steps: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    questions: list[Question] = Field(default_factory=list)
    answers: dict[str, str] = Field(default_factory=dict)
    history: list[dict] = Field(default_factory=list)
    reason: str = ""
    result: str | None = None
    revision: int = 1
    calls: int = 0
    due: float
    deadline: float | None = None
    delegated: bool = False


terminal = {"completed", "failed", "expired", "cancelled"}


def budget_used(row: dict, kind: Literal["calls", "requests", "tools"]) -> int:
    """Usage in the current authorization round. Stored counters remain lifetime totals."""
    total = row["task"]["calls"] if kind == "calls" else row.get("harness_usage", {}).get(kind, 0)
    rounds = row.get("budget_rounds")
    return total - rounds[-1][kind] if rounds else total
