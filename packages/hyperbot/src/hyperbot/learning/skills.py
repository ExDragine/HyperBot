"""Skill lifecycle. Only sanitized method data can reach a catalog."""

from __future__ import annotations

from typing import Any, Literal
from uuid import uuid4

from pydantic import Field
from pydantic_ai_harness import ArtifactScanner

from ..core import (
    Component,
    Conflict,
    Denied,
    Key,
    Model,
    Receipt,
    Stale,
    Text,
    Unconfirmed,
    canonical,
    check_payload,
    digest,
    invoke,
)


class Assessment(Model):
    sha256: Key
    case_ref: Key
    criterion: Key
    passed: bool
    risk: bool = False
    cost_micros: int = Field(default=0, ge=0)
    latency_ms: int = Field(default=0, ge=0)
    applied: bool = False
    seen: bool = False


class Method(Model):
    goal: Text
    triggers: list[Key] = Field(min_length=1, max_length=6)
    exclude: list[Key] = Field(min_length=1, max_length=6)
    inputs: Text
    steps: list[Text] = Field(min_length=1, max_length=8)
    stop: Text
    acceptance: Text


class Case(Model):
    group: Key
    kind: Literal["positive", "counter", "exclude"]
    input: Text
    required: list[Key]
    forbidden: list[Key]


class TrialPlan(Model):
    participants: list[Key] = Field(min_length=2, max_length=200)
    criterion: Key
    until: float
    origins: list[Literal["dialogue", "workbench"]] = ["dialogue", "workbench"]
    window_hours: int = Field(default=24, ge=1, le=168)
    minimum: int = Field(default=2, ge=1)
    max_missing: float = Field(default=0.1, ge=0, le=0.25)
    tolerance: float = Field(default=0, ge=0, le=0.2)
    max_cost_micros: int = Field(default=1000000, ge=1)
    max_latency_ms: int = Field(default=15000, ge=1)


SAMPLE_PATTERNS = {
    "shared_sample": r"https?://|file:|bearer |api[_-]?key|[\w.-]+@[\w.-]+|(?<!\d)1\d{10}(?!\d)|<\||\x60\x60\x60",
}
_SAMPLE_SCANNER = ArtifactScanner(extra_patterns=SAMPLE_PATTERNS)


def clean(value):
    if _SAMPLE_SCANNER.scan(canonical(value)).flagged:
        raise Denied("sensitive sample")


def matches(method, text):
    return (
        method
        and any(t in text for t in method["triggers"])
        and not any(t in text for t in method["exclude"])
    )


def valid(s, c, now):
    return not c.get("invalid") and all(s["sources"].get(k, {}).get("until", 0) > now for k in c["sources"])


def metrics(c, now):
    trial = c["trial"]
    plan = trial["plan"]
    result: dict[str, Any] = {}
    risk = False
    ready = True
    for group in ("baseline", "candidate"):
        rows = [r for r in trial["rows"].values() if r["arm"] == group]
        mature = [r for r in rows if r["at"] + plan["window_hours"] * 3600 <= now]
        assessed = [r["assessment"] for r in mature if r.get("assessment")]
        n = len(mature)
        missing = 1 - len(assessed) / n if n else 1
        for r in rows:
            x = r.get("assessment")
            if x and (
                x["risk"]
                or x["cost_micros"] > plan["max_cost_micros"]
                or x["latency_ms"] > plan["max_latency_ms"]
            ):
                risk = True
        result[group] = dict(
            assigned=len(rows),
            mature=n,
            missing=missing,
            provided=sum(r["provided"] for r in rows),
            adopted=sum(bool(r.get("adopted")) for r in mature),
            seen=sum(x["seen"] for x in assessed),
            applied=sum(x["applied"] for x in assessed),
            cost_micros=sum(x["cost_micros"] for x in assessed),
            latency_ms=sum(x["latency_ms"] for x in assessed),
            rate=sum(x["passed"] for x in assessed) / max(1, n),
        )
        ready &= n >= plan["minimum"] and missing <= plan["max_missing"] and n == len(rows)
    candidate = result["candidate"]
    ok = (
        candidate["rate"] > 0
        and candidate["rate"] + plan["tolerance"] >= result["baseline"]["rate"]
        and candidate["adopted"] > 0
        and candidate["applied"] > 0
    )
    result["recommendation"] = (
        "stop"
        if risk
        else ("review" if ok else "stop")
        if ready
        else "stop"
        if now >= plan["until"]
        else "observe"
    )
    return result


class Skills(Component):
    composer: Any
    predict: Any
    catalog: Any

    async def personal(self, a):
        await self.guard(a, "private")
        return await self.storage.apply("learning", a.owner)

    async def _cat(self, a, fn=None):
        return await self.storage.apply("catalog", a.scope, fn)

    async def share(self, a, task_id, text, until, *, sanitized):
        if sanitized is not True or not text.strip() or until <= self.clock():
            raise Denied("consent")
        clean(text)
        await self.guard(a, "share", task_id=task_id)
        r = (await self.personal(a))["turns"][task_id]
        x = r.get("assessment")
        check_payload(a, text)
        if not r.get("adopted") or not x or not x["passed"] or x["risk"]:
            raise Denied("independent success required")
        ref = digest(a.owner, task_id, r["revision"], text, until)
        data = dict(owner=a.owner, task=task_id, group=x["case_ref"], text=text, until=until)
        await self._cat(a, lambda s: s.setdefault("sources", {}).update({ref: data}))
        if (await self.personal(a)).get("turns", {}).get(task_id) != r:
            await self._invalidate(a, task_id)
            raise Stale(task_id)
        return ref

    async def _invalidate(self, a, task_id):
        def change(s):
            refs = {
                k for k, v in s.get("sources", {}).items() if v["owner"] == a.owner and v["task"] == task_id
            }
            for ref in refs:
                del s["sources"][ref]
            for c in s.get("candidates", {}).values():
                if refs.intersection(c["sources"]):
                    c.update(invalid=True, method=None)
                    c["events"].append("invalidated")
                rows = c.get("trial", {}).get("rows", {})
                if digest(a.owner, task_id) in rows:
                    rows[digest(a.owner, task_id)].update(assessment=None, adopted=False)

        await self._cat(a, change)

    async def prepare(self, a, name, sources, cases, *, sanitized, method=None, goal=None, expert=()):
        await self.guard(a, "review", name=name)
        if sanitized is not True:
            raise Denied("sanitize first")
        s = await self._cat(a)
        material = [s["sources"][ref] for ref in sources]
        samples = [{"group": m["group"], "text": m["text"]} for m in material] + [
            {"group": x["group"], "text": x["text"]} for x in expert
        ]
        groups = {m["group"] for m in samples}
        tests = [Case.model_validate(x) for x in cases]
        if (
            len(groups) < 2
            or len(groups) != len(samples)
            or {t.kind for t in tests} != {"positive", "counter", "exclude"}
        ):
            raise Conflict("training and holdouts required")
        for t in tests:
            if t.group in groups or (t.kind != "exclude" and (not t.required or not t.forbidden)):
                raise Conflict("invalid holdout")
            groups.add(t.group)
        clean([samples, goal, [t.model_dump() for t in tests]])
        if any(m["until"] <= self.clock() for m in material):
            raise Stale("source")
        method = Method.model_validate(
            method or await invoke(self.composer, {"goal": goal, "samples": samples})
        ).model_dump()
        clean(method)
        baseline = s.get("live", {}).get(name)
        old = s.get("candidates", {}).get(baseline)
        checks = []
        for t in tests:
            values = []
            for m in (old and old["method"], method):
                hit = bool(matches(m, t.input))
                text = await invoke(self.predict, {"input": t.input, "method": m if hit else None})
                values.append(
                    isinstance(text, str)
                    and all(x in text for x in t.required)
                    and not any(x in text for x in t.forbidden)
                    and (not hit if t.kind == "exclude" else True)
                )
            checks.append(dict(group=t.group, baseline=values[0], candidate=values[1]))
        await self.guard(a, "review", name=name)
        key = uuid4().hex
        c = dict(
            id=key,
            name=name,
            author=a.owner,
            sources=list(sources),
            method=method,
            baseline=baseline,
            checks=checks,
            status="evaluated" if all(x["candidate"] for x in checks) else "rejected",
            events=["draft", "evaluated"],
        )

        def save(state):
            if not valid(state, c, self.clock()) or state.get("live", {}).get(name) != baseline:
                raise Stale(key)
            state.setdefault("candidates", {})[key] = c
            return c

        return await self._cat(a, save)

    async def begin_trial(self, a, id, plan):
        await self.guard(a, "review", candidate=id)
        p = TrialPlan.model_validate(plan)
        if not self.clock() + p.window_hours * 3600 < p.until <= self.clock() + 30 * 86400:
            raise Conflict("window")
        if len(set(p.participants)) != len(p.participants):
            raise Conflict("participant")
        arms = {
            who: ("candidate" if i % 2 else "baseline")
            for i, who in enumerate(sorted(p.participants, key=lambda x: digest(id, x)))
        }

        def start(s):
            c = s["candidates"][id]
            if c["author"] == a.owner:
                raise Denied("author")
            if (
                not valid(s, c, self.clock())
                or c["status"] != "evaluated"
                or s.get("live", {}).get(c["name"]) != c["baseline"]
            ):
                raise Stale(id)
            if any(
                o["name"] == c["name"] and o["status"] == "trial" and valid(s, o, self.clock())
                for o in s["candidates"].values()
            ):
                raise Conflict("active trial")
            c.update(status="trial", trial=dict(plan=p.model_dump(), arms=arms, reviewer=a.owner, rows={}))
            c["events"].append("trial")
            return arms

        return await self._cat(a, start)

    def _select_methods(self, s, a, text, origin, task_id, trials, record):
        selected = {}
        for name, id in s.get("live", {}).items():
            if id:
                c = s["candidates"][id]
                if valid(s, c, self.clock()) and matches(c["method"], text):
                    selected[name] = c["method"]
        if trials:
            for c in s.get("candidates", {}).values():
                self._apply_trial(s, c, a, text, origin, task_id, record, selected)
        return list(selected.values())

    def _apply_trial(self, s, c, a, text, origin, task_id, record, selected):
        if c["status"] != "trial" or not valid(s, c, self.clock()):
            return
        trial = c["trial"]
        arm = trial["arms"].get(a.owner)
        p = trial["plan"]
        name = c["name"]
        if (
            not arm
            or origin not in p["origins"]
            or self.clock() >= p["until"]
            or s.get("live", {}).get(name) != c["baseline"]
        ):
            return
        if not matches(c["method"], text) or metrics(c, self.clock())["recommendation"] == "stop":
            return
        if arm == "candidate":
            selected[name] = c["method"]
        if not record:
            return
        trial["rows"].setdefault(
            digest(a.owner, task_id), dict(at=self.clock(), arm=arm, provided=name in selected)
        )

    async def methods(self, a, text, origin, task_id, *, record=True):
        personal = await self.personal(a)
        if personal.get("paused"):
            return []
        trials = personal.get("auto") and personal.get("trials")

        def resolve(s):
            return self._select_methods(s, a, text, origin, task_id, trials, record)

        state = await self._cat(a)
        if self.catalog:
            for name, version in state.get("live", {}).items():
                if await self.catalog.current(a.scope, name) != version:
                    raise Stale("external baseline changed")
        for c in state.get("candidates", {}).values():
            if c["status"] == "trial" and trials and a.owner in c["trial"]["arms"]:
                await self.guard(a, "trial", candidate=c["id"])
        await self.guard(a, "private")
        if not record:
            return resolve(state)
        if not trials:
            return resolve(state)
        return await self._cat(a, resolve)

    async def _record_trial(self, a, task_id, row):
        def record(s):
            for c in s.get("candidates", {}).values():
                if "trial" not in c:
                    continue
                trial = c["trial"]
                item = trial["rows"].get(digest(a.owner, task_id))
                if not item or trial["plan"]["criterion"] != row["assessment"]["criterion"]:
                    continue
                item.update(assessment=row["assessment"], adopted=row.get("adopted", False))
                if metrics(c, self.clock())["recommendation"] == "stop":
                    if c["status"] == "trial":
                        c["status"] = "stopped"
                    elif c["status"] == "published":
                        c["invalid"] = True
                    c["events"].append("risk_stop")

        await self._cat(a, record)

    async def inspect_skill(self, a, id):
        await self.guard(a, "inspect_skill", candidate=id)
        s = await self._cat(a)
        c = s["candidates"][id]
        return dict(
            candidate=c,
            proof=digest(c),
            valid=valid(s, c, self.clock()),
            metrics=metrics(c, self.clock()) if "trial" in c else None,
        )

    async def stop(self, a, id):
        await self.guard(a, "review", candidate=id)

        def stop(s):
            c = s["candidates"][id]
            if c["status"] != "trial":
                raise Conflict("inactive")
            c["status"] = "stopped"
            c["events"].append("stopped")

        await self._cat(a, stop)

    async def publish(self, a, id, proof, operation, *, realm_wide):
        if realm_wide is not True:
            raise Denied("release confirmation")
        return await self._release(a, id, operation, proof, False)

    async def rollback(self, a, id, operation):
        return await self._release(a, id, operation, None, True)

    def _check_release(self, s, a, id, proof, rollback):
        c = s["candidates"][id]
        live = s.get("live", {}).get(c["name"])
        if rollback:
            if live != id:
                raise Stale(id)
        else:
            if (
                c["status"] != "trial"
                or live != c["baseline"]
                or digest(c) != proof
                or not valid(s, c, self.clock())
            ):
                raise Stale(id)
            if a.owner in {c["author"], c["trial"]["reviewer"]}:
                raise Denied("independent publisher")
            if metrics(c, self.clock())["recommendation"] != "review":
                raise Conflict("trial incomplete")
        return c

    async def _apply_catalog_release(self, a, s, operation, op, first):
        if first:
            live = await self.catalog.current(a.scope, op["name"])
            if live != s.get("live", {}).get(op["name"]):
                raise Stale("catalog")
            target = op["target"]
            receipt = await self.catalog.apply(
                a.scope,
                operation,
                dict(
                    name=op["name"],
                    expected=live,
                    target=target,
                    method=s["candidates"][target]["method"] if target else None,
                ),
            )
        else:
            receipt = await self.catalog.lookup(a.scope, operation)
        if (
            not receipt
            or not Receipt.model_validate(receipt).confirmed
            or Receipt.model_validate(receipt).key != operation
        ):
            raise Unconfirmed(operation)

    def _reserve_release(self, s, a, id, operation, proof, rollback):
        ops = s.setdefault("operations", {})
        if operation in ops:
            if ops[operation]["input"] != [id, rollback, proof]:
                raise Conflict("operation changed")
            return False, ops[operation]
        c = self._check_release(s, a, id, proof, rollback)
        if any(not op["done"] and op["name"] == c["name"] for op in ops.values()):
            raise Conflict("pending release")
        target = c["baseline"] if rollback else id
        if target and not valid(s, s["candidates"][target], self.clock()):
            target = None
        ops[operation] = dict(input=[id, rollback, proof], name=c["name"], target=target, done=False)
        return True, ops[operation]

    async def _release(self, a, id, operation, proof, rollback):
        await self.guard(a, "release", candidate=id)

        first, op = await self._cat(a, lambda s: self._reserve_release(s, a, id, operation, proof, rollback))
        if op["done"]:
            return op
        if self.catalog:
            s = await self._cat(a)
            self._check_release(s, a, id, proof, rollback)
            await self._apply_catalog_release(a, s, operation, op, first)
        await self.guard(a, "release", candidate=id)

        def commit(s):
            row = s["operations"][operation]
            if row["done"]:
                return row
            c = self._check_release(s, a, id, proof, rollback)
            row["done"] = True
            s.setdefault("live", {})[c["name"]] = row["target"]
            c["status"] = "rolled_back" if rollback else "published"
            c["events"].append(c["status"])
            return row

        return await self._cat(a, commit)

    async def reconcile(self, a, operation):
        await self.guard(a, "release", operation=operation)
        id, rollback, proof = (await self._cat(a))["operations"][operation]["input"]
        return await self._release(a, id, operation, proof, rollback)
