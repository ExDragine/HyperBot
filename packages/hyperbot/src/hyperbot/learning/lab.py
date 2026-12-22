"""Owner-only skill generation. Generated Python is never evaluated by the host interpreter."""

from __future__ import annotations

import ast
import asyncio
import re
from collections.abc import Sequence
from typing import Literal

from pydantic import Field

from ..core import (
    Component,
    Conflict,
    Denied,
    Model,
    Receipt,
    Stale,
    canonical,
    check_payload,
    digest,
    invoke,
)
from .skills import Method, clean, matches


class Program(Model):
    method: Method
    code: str = Field(min_length=1, max_length=6000)


class Example(Model):
    text: str = Field(min_length=1, max_length=512)
    expected: str = Field(max_length=1024)
    kind: Literal["normal", "boundary", "invalid"]


class Challenge(Model):
    cases: list[Example] = Field(min_length=3, max_length=8)


def validate_program(program):
    clean(program.model_dump())
    tree = ast.parse(program.code)
    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.FunctionDef):
        raise Denied("one pure function required")
    fn = tree.body[0]
    if fn.name != "solve" or fn.decorator_list or len(fn.args.args) != 1:
        raise Denied("expected solve(text)")
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom, ast.Global, ast.Nonlocal, ast.ClassDef)):
            raise Denied("unsupported construct")
        if isinstance(node, ast.Attribute) and node.attr.startswith("_"):
            raise Denied("private attribute")
        if isinstance(node, ast.Name) and (
            node.id.startswith("_") or node.id in {"eval", "exec", "open", "compile", "input", "print"}
        ):
            raise Denied("unsafe name")


async def execute(program, text):
    from pydantic_monty import AsyncMonty, ResourceLimits

    validate_program(program)
    limits: ResourceLimits = {
        "max_feed_duration_secs": 1,
        "max_memory": 16 * 1024**2,
        "max_recursion_depth": 64,
    }
    async with (
        asyncio.timeout(5),
        AsyncMonty(max_processes=1) as pool,
        pool.checkout(limits=limits) as session,
    ):
        value = await session.feed_run(program.code + "\nsolve(sample)", inputs={"sample": text})
    if not isinstance(value, str) or len(value) > 8192:
        raise Denied("invalid sandbox output")
    return value


async def evaluate(program, challenge):
    clean(challenge.model_dump())
    cases = challenge.cases
    if (
        {x.kind for x in cases} != {"normal", "invalid", "boundary"}
        or len({x.text for x in cases}) != len(cases)
        or len({x.expected for x in cases}) < 2
    ):
        raise Conflict("need independent test cases")

    return await evaluate_examples(program, cases, "skill evaluation failed")


async def evaluate_examples(program, cases, failure):
    from pydantic_evals import Case
    from pydantic_evals.evaluators import EqualsExpected

    from .evaluation import evaluate_cases

    async def solve(text: str) -> str:
        return await execute(program, text)

    results = await evaluate_cases(
        "private-skill",
        [Case(name=f"{x.kind}-{i}", inputs=x.text, expected_output=x.expected) for i, x in enumerate(cases)],
        solve,
        EqualsExpected(),
        time_limit=6,
    )
    if not all(ok for _, ok in results):
        raise Denied(failure)
    return len(cases)


class SkillLab(Component):
    """Isolated, consent-based personal skills. Never grants new host or shared catalog permissions."""

    async def _state(self, a, fn=None):
        await self.guard(a, "private")
        return await self.storage.apply("learning", a.owner, fn)

    @staticmethod
    def _skill_requirement(a, state, replace, goal, examples):
        parent = None
        if replace:
            parent = state.get("private_skills", {}).get(replace)
            if not parent or not parent["active"] or "regression" not in parent:
                raise Conflict("no tested predecessor")
        samples = [Example.model_validate(x) for x in examples]
        if len(samples) > 4 or len({x.text for x in samples}) != len(samples):
            raise ValueError("up to four distinct examples")
        context = {"goal": goal}
        if samples:
            context["examples"] = [x.model_dump() for x in samples]
        if parent:
            context["previous"] = parent["program"]["method"]
        check_payload(a, context)
        clean(context)
        requirement = canonical(context) if samples or parent else goal
        return parent, samples, requirement

    async def propose(
        self, a, goal, *, compose, challenge, verify, automatic=False, examples=(), replace=None
    ):
        check_payload(a, goal)
        clean(goal)
        await self.guard(a, "propose_skill")
        state = await self._state(a)
        if state.get("paused") or (automatic and not state.get("private_skill_auto")):
            raise Denied("generation disabled")
        epoch = state.get("skill_epoch", 0)
        parent, samples, requirement = self._skill_requirement(a, state, replace, goal, examples)
        # The test writer sees the goal, never the implementation or its output.
        raw_tests = await invoke(challenge, requirement)
        tests = Challenge.model_validate(raw_tests)
        await self.guard(a, "propose_skill")
        program = Program.model_validate(await invoke(compose, requirement))
        check_payload(a, [program.model_dump(), tests.model_dump()])
        passed = await evaluate(program, tests)
        regression = tests.model_dump()
        if parent:
            passed += await evaluate(program, Challenge.model_validate(parent["regression"]))
            samples = [Example.model_validate(x) for x in parent.get("examples", [])] + samples
        if len(samples) > 8:
            raise Conflict("too many demonstrations")
        if samples:
            passed += await evaluate_examples(program, samples, "demonstration failed")
        packet = {
            "goal": requirement,
            "parent": replace,
            "program": program.model_dump(),
            "tests": tests.model_dump(),
            "passed": passed,
        }
        if await invoke(verify, packet) is not True:
            raise Denied("skill rejected")
        await self.guard(a, "propose_skill")
        key = digest(a.owner, packet)[:16]

        def save(s):
            if s.get("paused") or s.get("skill_epoch", 0) != epoch:
                raise Stale("authorization changed")
            skills = s.setdefault("private_skills", {})
            if key not in skills and len(skills) >= 32:
                raise Conflict("skill limit")
            return skills.setdefault(
                key,
                {
                    "id": key,
                    "program": program.model_dump(),
                    "passed": passed,
                    "active": False,
                    "parent": replace,
                    "regression": regression,
                    "examples": [x.model_dump() for x in samples],
                },
            )

        return await self._state(a, save)

    async def enable_traces(self, a, enabled: bool):
        await self.guard(a, "manage_skill")

        def update(s):
            s["trace_enabled"] = enabled is True
            if not enabled:
                s.pop("traces", None)

        await self._state(a, update)

    async def trace(self, a, tools: Sequence[str], *, receipt: Receipt):
        """Collect tool names only. No arguments, content, or executable steps."""
        if not tools or not receipt.confirmed:
            return
        await self.guard(a, "skill_trace", turn=receipt.key)
        if len(tools) > 12 or not all(re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]{0,63}", t) for t in tools):
            raise ValueError("invalid tool sequence")
        check_payload(a, tools)
        turn = digest(a.owner, receipt.key)

        def record(s):
            if s.get("paused") or not s.get("trace_enabled"):
                return
            items = s.setdefault("traces", [])
            if not any(x["turn"] == turn for x in items):
                s["traces"] = [*items[-31:], dict(turn=turn, tools=list(tools))]

        await self._state(a, record)

    async def patterns(self, a):
        state = await self._state(a)
        if not state.get("trace_enabled") or state.get("paused"):
            return []
        from collections import Counter

        counts = Counter(tuple(x["tools"]) for x in state.get("traces", []))
        return [dict(tools=list(tools), count=count) for tools, count in counts.most_common(5) if count >= 2]

    async def configure(self, a, enabled):
        await self.guard(a, "manage_skill")

        def update(s):
            s.update(private_skill_auto=bool(enabled), skill_epoch=s.get("skill_epoch", 0) + 1)

        await self._state(a, update)

    async def decide(self, a, key, accept):
        await self.guard(a, "manage_skill", skill=key)

        def update(s):
            items = s["private_skills"]
            if accept:
                validate_program(Program.model_validate(items[key]["program"]))
                if parent := items[key].get("parent"):
                    if not items.get(parent, {}).get("active") or items[key].get("retired"):
                        raise Stale("predecessor changed")
                    items[parent].update(active=False, retired=True)
                if items[key].get("retired"):
                    raise Conflict("retired skill")
                items[key]["active"] = True
            else:
                del items[key]
            s["skill_epoch"] = s.get("skill_epoch", 0) + 1

        await self._state(a, update)

    async def list(self, a):
        return list((await self._state(a)).get("private_skills", {}).values())

    async def recall(self, a, text):
        state = await self._state(a)
        if state.get("paused"):
            return []
        return [
            {"id": row["id"], "method": row["program"]["method"]}
            for row in state.get("private_skills", {}).values()
            if row["active"] and matches(row["program"]["method"], text)
        ]

    async def run(self, a, key, text):
        await self.guard(a, "use_skill", skill=key)
        if len(text) > 4096:
            raise Denied("input too long")
        check_payload(a, text)
        state = await self._state(a)
        item = state.get("private_skills", {}).get(key)
        if not item or not item["active"] or state.get("paused"):
            raise Denied("inactive")
        result = await execute(Program.model_validate(item["program"]), text)
        await self.guard(a, "use_skill", skill=key)
        current = await self._state(a)
        if current.get("skill_epoch", 0) != state.get("skill_epoch", 0) or current.get("paused"):
            raise Stale("skill changed")
        return result
