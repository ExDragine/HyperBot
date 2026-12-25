"""Owner-private, evidence-backed methods for other goals. No saved arguments or capability grants."""

from __future__ import annotations

import re
from copy import deepcopy
from uuid import uuid4

from pydantic import Field

from .atlas.coordinator import TaskComponent
from .atlas.models import terminal
from .core import Conflict, Denied, Model, Stale, Text, canonical, check_payload, digest, invoke
from .learning.evaluation import evaluate_cases
from .learning.skills import Method, clean, matches

TOOLS = {
    "pages": "fetch_page",
    "read_files": "read_file",
    "read_apps": "read_app",
    "write_files": "write_file",
    "post_apps": "post_app",
}
WRITES = {"write_file", "post_app"}


class SkillCheck(Model):
    passed: bool
    reason: str = Field(default="", max_length=240)
    positive: Text = Field(max_length=180)
    unrelated: Text = Field(max_length=180)
    excluded: Text = Field(max_length=180)


def _tools(resources):
    return {tool for field, tool in TOOLS.items() if resources and getattr(resources, field)}


def trace(task):
    """Only the execution host may author these fields, after the real operation returns."""
    sequence = []
    for entry in task["history"]:
        read = entry.get("goal_read")
        if read and not read["ok"]:
            raise Conflict("failed read in example")
        op = entry.get("goal_op")
        if not op and read:
            op = TOOLS.get(read["source"].partition(":")[0])
        if op:
            if op not in TOOLS.values():
                raise Conflict("unsupported goal operation")
            sequence.append(op)
    return sequence


def _example(state, owner, task_id):
    row = state.get("tasks", {}).get(task_id, {})
    key = row.get("origin_goal")
    goal = state.get("goals", {}).get(key)
    if not goal or not goal.get("adaptive", True) or task_id not in goal["links"]:
        raise Conflict("no source goal")
    task = row["task"]
    ticket = row.get("automatic", {})
    feedback = goal.get("feedback", {}).get(task_id)
    accepted = task_id in goal["accepted"]
    if not (feedback["rating"] == "helpful" if feedback else accepted):
        raise Conflict("explicit owner endorsement required")
    if not task["delegated"] or task["status"] != "completed" or not task["result"] or ticket.get("skill_id"):
        raise Conflict("only original completed goal work")
    proof = digest(owner, task_id, task["result"])
    if row.get("goal_verified") != proof and not any(
        a["id"] == task_id and a["hash"] == proof for a in state.get("artifacts", [])
    ):
        raise Conflict("no verified result")
    steps = trace(task)
    if (
        len(steps) > 8
        or bool(steps) != bool(ticket.get("resources"))
        or sum(op in WRITES for op in steps) != len(row.get("effects", {}))
    ):
        raise Conflict("unverified tool sequence")
    method = ticket.get("approach", "tool/general" if steps else "offline/general")
    signature = digest(key, task_id, proof, goal["links"][task_id], method, steps, feedback)
    example = dict(goal=key, task=task_id, approach=method, tools=steps, proof=signature)
    if ticket.get("cooperate"):
        from .goal_team import Organization, SmallOrganization

        if not row.get("team_audit", {}).get("reviews"):
            raise Conflict("unreviewed team")
        plan = row["organization"]
        schema = Organization if "specialist" in plan else SmallOrganization
        roles = schema.model_validate(plan)
        audit = row["team_audit"]
        # Older checkpoints listed the lead and specialist first, in that order.
        expected = [roles.lead] + ([roles.specialist] if isinstance(roles, Organization) else [])
        if audit.get("as_planned", True) and audit["assignments"][: len(expected)] == expected:
            example["organization"] = roles.model_dump()
    return example


def _pattern(example):
    return example["approach"], tuple(example["tools"]), canonical(example.get("organization"))


def _source_data(state, owner, ids):
    if not 1 <= len(ids) <= 4 or len(set(ids)) != len(ids):
        raise Conflict("select one to four distinct examples")
    examples = [_example(state, owner, key) for key in ids]
    if len({_pattern(e) for e in examples}) != 1:
        raise Conflict("different approaches or tool order")
    return examples


def _live(state, owner, skill):
    try:
        return all(
            _example(state, owner, e["task"]) == e and e.get("organization") == skill.get("organization")
            for e in skill["examples"]
        )
    except Conflict:
        return False


def _approval(state, item):
    preview = dict(**_public(item), active=item["active"], sources=[e["task"] for e in item["examples"]])
    if item.get("organization"):
        preview["source_assignments"] = [
            state["tasks"][key]["team_audit"]["assignments"] for key in preview["sources"]
        ]
    binding = digest(preview) if item.get("organization") else digest(_public(item), item["active"])
    return binding, preview


def _public(skill):
    return {
        k: skill[k] for k in ("id", "method", "approach", "tools", "passed", "organization") if k in skill
    }


async def execution_method(turn):
    key = turn.row.get("automatic", {}).get("skill_id")
    if not key:
        return None
    await turn.check()
    state = await turn.host._db(turn.a)
    turn.active(state)
    return _public(state["goal_skills"][key])


def applicable(skill, text, available):
    return set(skill["tools"]) <= available and matches(skill["method"], text)


def recall(state, owner, goal, resources, *, only=None):
    if not goal.adaptive or goal.status != "active" or goal.ready:
        return {}
    milestone = goal.plan.milestones[goal.current - 1]
    text = "\n".join((goal.title, milestone.name, milestone.criterion))
    rejected = {
        state["tasks"][key].get("automatic", {}).get("skill_id")
        for key, value in goal.feedback.items()
        if value.rating == "unhelpful"
    }
    available = _tools(resources)
    return {
        key: _public(skill)
        for key, skill in state.get("goal_skills", {}).items()
        if (only is None or key == only)
        and skill["active"]
        and key not in rejected
        and not any(e["goal"] == goal.id for e in skill["examples"])
        and applicable(skill, text, available)
        and _live(state, owner, skill)
    }


def compatible(skill, candidate):
    return bool(
        skill
        and skill["approach"] == f"{candidate.kind}/{candidate.strategy}"
        and set(skill["tools"]) == _tools(candidate.resources)
    )


def live_for(state, owner, key, target):
    item = state.get("goal_skills", {}).get(key)
    return bool(
        item
        and item["active"]
        and state["goals"][target].get("adaptive", True)
        and not any(e["goal"] == target for e in item["examples"])
        and _live(state, owner, item)
    )


def invalidate(state, goal_id, task_id=None):
    """Evidence withdrawal is final. Restoring a preference cannot silently re-enable an old method."""
    skills = state.get("goal_skills", {})
    for key, item in list(skills.items()):
        if any(e["goal"] == goal_id and (task_id is None or e["task"] == task_id) for e in item["examples"]):
            del skills[key]


def _private_pattern(private: set[str]):
    # Short aliases may also occur within an ordinary word. Do not match JSON field names.
    patterns = [
        rf"(?<![a-zA-Z0-9_]){re.escape(v)}(?![a-zA-Z0-9_])" if len(v) <= 2 and v.isascii() else re.escape(v)
        for v in sorted(private, key=len, reverse=True)
    ]
    return re.compile("|".join(patterns), re.IGNORECASE)


def _materials(state, examples):
    samples = []
    private = set()
    for example in examples:
        key = example["task"]
        row = state["tasks"][key]
        goal = state["goals"][example["goal"]]
        milestone = goal["plan"]["milestones"][goal["links"][key] - 1]
        private.update((key, goal["id"]))
        for values in (row.get("automatic", {}).get("resources") or {}).values():
            private.update(values)
        samples.append(
            dict(
                criterion=milestone["criterion"],
                rationale=row.get("automatic", {}).get("rationale", ""),
                plan=[
                    step["content"]
                    for step in row.get("plan", [])
                    if isinstance(step, dict) and step.get("content")
                ][:8],
            )
        )

    masked = _private_pattern(private)

    def redact(text):
        return masked.sub("[资源]", text)

    for sample in samples:
        sample["criterion"] = redact(sample["criterion"])[:240]
        sample["rationale"] = redact(sample["rationale"])[:160]
        sample["plan"] = [redact(step)[:240] for step in sample["plan"]]
    packet = dict(approach=examples[0]["approach"], tools=examples[0]["tools"], samples=samples)
    if "organization" in examples[0]:
        packet["organization"] = examples[0]["organization"]
        packet["execution"] = [
            dict(
                parent_tasks=1,
                operations=e["tools"],
                writes=len(state["tasks"][e["task"]].get("effects", {})),
                assignments=state["tasks"][e["task"]]["team_audit"]["assignments"],
                reviewed=state["tasks"][e["task"]]["team_audit"]["reviews"],
                accepted=e["task"] in state["goals"][e["goal"]]["accepted"],
            )
            for e in examples
        ]
    # Only the source-side checker sees outcome excerpts. Neither drafts nor target goals get these.
    outcomes = [redact(state["tasks"][e["task"]]["task"]["result"])[:800] for e in examples]
    clean([packet, outcomes])
    return packet, outcomes, masked


async def _evaluate(skill, check):
    from pydantic_evals import Case
    from pydantic_evals.evaluators import EqualsExpected

    clean(check.model_dump())
    words = skill["method"]["triggers"]
    if (
        not check.passed
        or any(t in check.unrelated for t in words)
        or not any(t in check.excluded for t in words)
        or len({check.positive, check.unrelated, check.excluded}) != 3
    ):
        raise Denied("missing independent exclusion challenge")
    cases = [
        Case(name=name, inputs=(text, list(TOOLS.values())), expected_output=expected)
        for name, text, expected in [
            ("positive", check.positive, True),
            ("unrelated", check.unrelated, False),
            ("excluded", check.excluded, False),
        ]
    ]
    for tool in sorted(set(skill["tools"])):
        cases.append(
            Case(
                name="missing-" + tool,
                inputs=(check.positive, sorted(set(TOOLS.values()) - {tool})),
                expected_output=False,
            )
        )

    async def probe(inputs):
        text, available = inputs
        return bool(applicable(skill, text, set(available)))

    results = await evaluate_cases("goal-skill", cases, probe, EqualsExpected(), time_limit=5)
    if not all(ok for _, ok in results):
        raise Denied("goal skill evaluation failed")
    return len(cases)


class GoalSkills(TaskComponent):
    """Methods share the Atlas owner transaction so revocation fences queued and running work."""

    def __init__(self, agent):
        super().__init__(storage=agent.storage, authorize=agent.authorize, clock=agent.clock)
        self.agent = agent

    async def catalog(self, a):
        await self.guard(a, "goal_read")
        state = await self._db(a)
        groups = {}
        for key, row in state.get("tasks", {}).items():
            if not row.get("origin_goal") or row["task"]["status"] != "completed":
                continue
            try:
                example = _example(state, a.owner, key)
            except Conflict:
                continue
            await self.guard(a, "inspect", task_id=key)
            signature = _pattern(example)
            group = groups.setdefault(
                signature, dict(approach=example["approach"], tools=example["tools"], sources=[])
            )
            if "organization" in example:
                group["organization"] = example["organization"]
            group["sources"].append(dict(goal=example["goal"], task=key))
        transfers = await self._transfers(a, state)
        skills = []
        for skill in state.get("goal_skills", {}).values():
            if not _live(state, a.owner, skill):
                continue
            skills.append(
                dict(
                    **_public(skill),
                    active=skill["active"],
                    sources=[e["task"] for e in skill["examples"]],
                    transfers=transfers[skill["id"]],
                )
            )
        return dict(
            patterns=sorted(groups.values(), key=lambda g: -len(g["sources"])),
            skills=skills,
        )

    async def _transfers(self, a, state):
        totals = {
            key: dict(completed=0, endorsed=0, unhelpful=0, failed=0) for key in state.get("goal_skills", {})
        }
        for task_id, row in state.get("tasks", {}).items():
            key = row.get("automatic", {}).get("skill_id")
            if key not in totals:
                continue
            counts = totals[key]
            goal = state.get("goals", {}).get(row["origin_goal"])
            if not goal or not goal.get("adaptive", True) or task_id not in goal["links"]:
                continue
            await self.guard(a, "inspect", task_id=task_id)
            status = row["task"]["status"]
            rating = goal.get("feedback", {}).get(task_id, {}).get("rating")
            counts["unhelpful"] += int(rating == "unhelpful")
            if status == "completed":
                counts["completed"] += 1
                audit = row.get("team_audit", {})
                if audit.get("reused") and audit.get("as_planned", True):
                    counts["team_reuses"] = counts.get("team_reuses", 0) + 1
                counts["endorsed"] += int(rating == "helpful" if rating else task_id in goal["accepted"])
            elif status in {"expired", "failed", "blocked"}:
                counts["failed"] += 1
        return totals

    async def propose(self, a, task_ids, *, compose, verify):
        ids = sorted(task_ids)
        await self.guard(a, "goal_manage", operation="distill", sources=ids)
        for key in ids:
            await self.guard(a, "inspect", task_id=key)
        state = await self._db(a)
        examples = _source_data(state, a.owner, ids)
        packet, outcomes, masked = _materials(state, examples)
        check_payload(a, [packet, outcomes])
        method = Method.model_validate(await invoke(compose, deepcopy(packet))).model_dump()
        clean(method)
        check_payload(a, method)
        if len(canonical(method)) > 1400 or masked.search(canonical(list(method.values()))):
            raise Denied("method contains private arguments or is too long")
        draft = dict(
            id=uuid4().hex[:16],
            method=method,
            tools=examples[0]["tools"],
            approach=examples[0]["approach"],
            examples=examples,
            active=False,
        )
        if "organization" in examples[0]:
            draft["organization"] = examples[0]["organization"]
        evidence = {**packet, "outcomes": outcomes, "method": method}
        if "organization" in draft:
            # Source-only cross-check. Reuse exactly the read excerpts already passed to
            # the task verifier, never fetch again or send excerpts to the composer.
            excerpts = [
                [
                    masked.sub("[资源]", item["excerpt"])[:1500]
                    for entry in state["tasks"][e["task"]]["task"]["history"]
                    if entry.get("goal_read", {}).get("ok")
                    for item in entry.get("evidence", [])
                ]
                for e in examples
            ]
            clean(excerpts)
            check_payload(a, excerpts)
            evidence["read_excerpts"] = excerpts
        review = SkillCheck.model_validate(await invoke(verify, deepcopy(evidence)))
        draft["passed"] = await _evaluate(draft, review)
        await self.guard(a, "goal_manage", operation="distill", sources=ids)
        for key in ids:
            await self.guard(a, "inspect", task_id=key)

        def save(s):
            if not _live(s, a.owner, draft):
                raise Stale("training evidence withdrawn")
            skills = s.setdefault("goal_skills", {})
            for item in skills.values():
                if item["examples"] == examples and item["method"] == method:
                    return _public(item)
            if len(skills) >= 32:
                raise Conflict("goal skill limit")
            skills[draft["id"]] = draft
            return _public(draft)

        return await self._db(a, save)

    async def preview(self, a, key):
        await self.guard(a, "goal_read")
        state = await self._db(a)
        item = state.get("goal_skills", {}).get(key)
        if not item or not _live(state, a.owner, item):
            raise Stale("skill unavailable")
        for e in item["examples"]:
            await self.guard(a, "inspect", task_id=e["task"])
        return _approval(state, item)

    async def decide(self, a, key, *, activate: bool, expected):
        await self.guard(
            a, "goal_manage", operation="decide_skill", skill_id=key, activate=activate, expected=expected
        )
        if (await self.preview(a, key))[0] != expected:
            raise Stale("skill approval changed")

        def change(s):
            item = s.get("goal_skills", {}).get(key)
            if not item or not _live(s, a.owner, item) or _approval(s, item)[0] != expected:
                raise Stale("skill changed")
            if activate:
                if item["active"]:
                    raise Stale("invalid evidence or already enabled")
                item["active"] = True
            else:
                del s["goal_skills"][key]
                for row in s.get("tasks", {}).values():
                    if (
                        row.get("automatic", {}).get("skill_id") == key
                        and row["task"]["status"] not in terminal
                    ):
                        self.agent._transition(s, row, "cancelled", "skill withdrawn")
            return key

        return await self._db(a, change)
