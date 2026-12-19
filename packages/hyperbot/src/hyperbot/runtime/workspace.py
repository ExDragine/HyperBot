"""Per-owner capabilities, action decisions and versioned work products."""

from __future__ import annotations

import re
from typing import Literal
from uuid import uuid4

from pydantic import Field

from ..atlas.coordinator import TaskComponent
from ..atlas.models import Scope
from ..core import Conflict, Denied, Model, Stale, check_payload, digest

SCOPES = frozenset(
    (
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
    )
)


class ActionPolicy(Model):
    scope: Scope
    risk: Literal["read", "local", "external", "destructive"]

    def decide(self, granted, *, trusted=False):
        if self.scope not in granted:
            return "deny"
        if self.risk == "read" or (self.risk == "local" and trusted):
            return "allow"
        return "approve"


class Product(Model):
    name: str = Field(min_length=1, max_length=80)
    kind: Literal["document", "dataset", "page", "app", "code", "report", "asset"] = "document"
    content: str = Field(min_length=1, max_length=60000)
    sources: list[str] = Field(default_factory=list, max_length=20)


class Library(TaskComponent):
    _fields = ("library",)

    async def list(self, a):
        await self.guard(a, "library_read")
        return [
            {"id": key, **{k: r[-1][k] for k in ("name", "at", "version", "kind", "hash", "task")}}
            for key, r in (await self._db(a)).get("library", {}).items()
        ]

    async def get(self, a, key, version=0):
        await self.guard(a, "library_read", id=key)
        rows = (await self._db(a))["library"][key]
        item = next((r for r in rows if r["version"] == version), None) if version else rows[-1]
        if item is None:
            raise Conflict("revision unavailable")
        return item

    async def save(self, a, product: Product, *, task="", key="", expected=0):
        data = Product.model_validate(product).model_dump()
        if data["kind"] == "dataset":
            import json

            if not isinstance(json.loads(data["content"]), (dict, list)):
                raise ValueError("expected JSON data")
        check_payload(a, data)
        await self.guard(a, "library_save", id=key, task_id=task, expected=expected, kind=data["kind"])
        if not key:
            key = uuid4().hex[:16]
        if not re.fullmatch("[a-f0-9]{16}", key):
            raise ValueError("id")

        def change(s):
            lib = s.setdefault("library", {})
            if not expected and key not in lib and len(lib) >= 64:
                raise Conflict("library full")
            rows = lib.setdefault(key, [])
            if (rows[-1]["version"] if rows else 0) != expected:
                raise Stale("revision changed")
            if rows and rows[-1]["kind"] != data["kind"]:
                raise Conflict("incompatible kind")
            item = dict(**data, id=key, version=expected + 1, task=task, at=self.clock(), hash=digest(data))
            rows.append(item)
            del rows[:-12]
            if sum(len(r["content"].encode()) for history in lib.values() for r in history) > 4000000:
                raise Conflict("library byte limit")
            return item

        return await self._db(a, change)

    async def delete(self, a, key, expected):
        await self.guard(a, "library_manage", id=key)

        def remove(s):
            if s["library"][key][-1]["version"] != expected:
                raise Stale("revision changed")
            del s["library"][key]

        await self._db(a, remove)

    async def rollback(self, a, key, version, expected):
        await self.guard(a, "library_manage", id=key)
        old = await self.get(a, key, version)
        return await self.save(
            a, Product(**{k: old[k] for k in Product.model_fields}), key=key, expected=expected
        )

    async def usage(self, a):
        await self.guard(a, "library_read")
        state = await self._db(a)
        totals = {}
        for row in state.get("tasks", {}).values():
            for key, count in row.get("harness_usage", {}).items():
                if isinstance(count, int):
                    totals[key] = totals.get(key, 0) + count
        return dict(total=totals, background=state.get("meter", {}))


class Experiments(TaskComponent):
    """Private, paired offline replays. No tool is bound to the candidate model."""

    async def replay(self, a, flow, examples, *, generate, judge):
        from pydantic_evals import Case
        from pydantic_evals.evaluators import Evaluator

        from ..core import invoke
        from ..learning.evaluation import evaluate_cases

        await self.guard(a, "workflow_manage", id=flow)
        s = await self._db(a)
        candidate = s["workflows"][flow]
        if (
            not 1 <= len(examples) <= 5
            or len(set(examples)) != len(examples)
            or candidate["example"] in examples
        ):
            raise Conflict("use independent holdouts")
        cases, refs = [], {}
        for key in examples:
            ref = next((r for r in s.get("artifacts", []) if r["id"] == key), None)
            if not ref:
                raise Conflict("missing work sample")
            t = s["tasks"][key]["task"]
            packet = dict(
                goal=t["objective"], materials=[h["materials"] for h in t["history"] if "materials" in h]
            )
            refs[key] = ref
            cases.append(
                Case(name=key, inputs=packet, expected_output=t["result"], metadata=ref.get("feedback", ""))
            )

        async def solve(inputs):
            response = await invoke(generate, dict(**inputs, procedure=candidate["spec"]))
            check_payload(a, response)
            if not isinstance(response, str) or not response.strip() or len(response) > 8192:
                raise Denied("candidate result")
            return response

        class Review(Evaluator):
            async def evaluate(self, ctx):
                return (
                    await invoke(
                        judge,
                        dict(
                            **ctx.inputs,
                            baseline=ctx.expected_output,
                            result=ctx.output,
                            acceptance=candidate["spec"]["acceptance"],
                            feedback=ctx.metadata,
                        ),
                    )
                ) is True

        results = await evaluate_cases("private-workflow", cases, solve, Review())
        trials = [
            dict(
                id=c.name,
                hash=refs[c.name]["hash"],
                passed=passed,
                latency_ms=int(c.task_duration * 1000),
                baseline_chars=len(c.expected_output),
                candidate_chars=len(c.output),
                baseline_usage=refs[c.name]["usage"],
            )
            for c, passed in results
        ]
        await self.guard(a, "workflow_manage", id=flow)

        def commit(current):
            row = current["workflows"][flow]
            if row != candidate or current.get("artifacts") != s.get("artifacts"):
                raise Stale("examples or workflow changed")
            prior = row.setdefault("trials", {})
            prior.update({t["id"]: t for t in trials})
            return trials

        return await self._db(a, commit)

    async def promote(self, a, flow, previous, *, rollback=False):
        await self.guard(a, "workflow_manage", id=flow, previous=previous)
        from .runs import bind

        def change(s):
            old, new = s["workflows"][previous], s["workflows"][flow]
            if flow == previous or not old["active"] or new["active"]:
                raise Conflict("invalid version")
            if rollback:
                if old.get("previous") != flow:
                    raise Conflict("no rollback")
            else:
                trials = new.get("trials", {})
                refs = {r["id"]: r["hash"] for r in s.get("artifacts", [])}
                if len(trials) < 2 or not all(
                    t["passed"] and refs.get(k) == t["hash"] for k, t in trials.items()
                ):
                    raise Denied("two passing replays required")
                new["previous"] = previous
            old["active"] = False
            new["active"] = True
            new["binding"] = bind(s, "", "", flow)

        await self._db(a, change)
