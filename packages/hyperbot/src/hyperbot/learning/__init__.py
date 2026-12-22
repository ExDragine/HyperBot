from __future__ import annotations

import hashlib
from uuid import uuid4

from ..core import Conflict, Denied, Stale, check_payload, digest, invoke
from .memory import Preference, Signal, consolidate, parse_instruction, select
from .skills import Skills


def content_hash(result):
    return hashlib.sha256(result if isinstance(result, bytes) else result.encode()).hexdigest()


class ContinuousLearning(Skills):
    def __init__(
        self,
        *,
        model=None,
        extractor=None,
        read_log=None,
        read_evidence=None,
        composer=None,
        predict=None,
        catalog=None,
        **kwargs,
    ):
        super().__init__(**kwargs)
        if model is not None:
            from ..adapters.pydantic_ai import as_model

            provider = as_model(model)
            extractor = extractor or provider.callback("extractor")
            composer = composer or provider.callback("composer")
            predict = predict or provider.callback("predict")
        self.extractor, self.read_log, self.read_evidence = extractor, read_log, read_evidence
        self.composer, self.predict, self.catalog = composer, predict, catalog

    async def _personal(self, a, fn=None):
        return await self.storage.apply("learning", a.owner, fn)

    async def configure(self, a, *, auto=None, paused=None, trials=None):
        await self.guard(a, "private")

        def change(s):
            for k, v in dict(auto=auto, paused=paused, trials=trials).items():
                if v is not None:
                    if type(v) is not bool:
                        raise TypeError(k)
                    s[k] = v
            s["epoch"] = s.get("epoch", 0) + 1

        await self._personal(a, change)

    async def remember(self, a, preference, *, expected=None):
        p = Preference.model_validate(preference)
        check_payload(a, p.model_dump())
        await self.guard(a, "private")

        def change(s):
            if s.get("paused"):
                raise Denied("paused")
            items = s.setdefault("memories", {})
            old = items.get(p.topic, {})
            if expected is not None and old.get("revision", 0) != expected:
                raise Stale(p.topic)
            items[p.topic] = dict(
                preference=p.model_dump(), explicit=True, revision=old.get("revision", 0) + 1
            )
            consolidate(s, self.clock())

        await self._personal(a, change)

    async def forget(self, a, topic):
        await self.guard(a, "private")

        await self._personal(a, lambda s: self._forget(s, topic))

    def _forget(self, s, topic):
        s.get("memories", {}).pop(topic, None)
        s["epoch"] = s.get("epoch", 0) + 1
        for row in s.get("turns", {}).values():
            row["signals"] = [x for x in row.get("signals", []) if x["topic"] != topic]
            row["forgotten"] = list(set(row.get("forgotten", [])) | {topic})
        consolidate(s, self.clock())

    async def recall(self, a, text, origin="dialogue", override=()):
        s = await self.personal(a)
        return select(s, text, origin, self.clock(), override)

    async def validate_context(self, a, text, task_id, context):
        origin = context["origin"]
        prefs = await self.recall(a, text, origin)
        methods = await self.methods(a, text, origin, task_id, record=False)
        if not all(x in prefs for x in context["preferences"]) or not all(
            x in methods for x in context["skills"]
        ):
            raise Denied("learning material withdrawn")

    async def capabilities(self, a, text, task_id, origin="dialogue"):
        """Build read-only capabilities for a single host Agent.run. No automatic capture."""
        from .harness import learning_capabilities

        check_payload(a, text)
        if origin not in ("dialogue", "workbench"):
            raise ValueError("origin")
        context = dict(
            origin=origin,
            preferences=await self.recall(a, text, origin),
            skills=await self.methods(a, text, origin, task_id),
        )

        async def check():
            await self.validate_context(a, text, task_id, context)

        return learning_capabilities(context, check)

    def _apply_instruction(self, s, task_id, text, origin, command):
        binding = digest(text, origin)
        prior = s.setdefault("commands", {}).get(task_id)
        if prior and prior != binding:
            raise Conflict("command changed")
        if not prior:
            if task_id in s.get("turns", {}) or task_id in s.get("revoked", []):
                raise Conflict("task reused")
            kind, argument = command
            if kind == "remember":
                items = s.setdefault("memories", {})
                items[argument.topic] = dict(
                    preference=argument.model_dump(),
                    explicit=True,
                    revision=items.get(argument.topic, {}).get("revision", 0) + 1,
                )
            else:
                self._forget(s, argument)
            s["commands"][task_id] = binding

    async def begin(self, a, task_id, text, origin="dialogue", *, history=None):
        check_payload(a, text)
        if origin not in ("dialogue", "workbench"):
            raise ValueError("origin")
        await self.guard(a, "private")

        command = None if history else parse_instruction(text)

        def capture(s):
            if s.get("paused"):
                return []
            if command:
                self._apply_instruction(s, task_id, text, origin, command)
                return []
            if task_id in s.get("commands", {}):
                raise Conflict("command changed")
            prefs = select(s, text, origin, self.clock())
            if not s.get("auto"):
                return prefs
            turns = s.setdefault("turns", {})
            if task_id in s.get("revoked", []):
                raise Denied("withdrawn")
            if task_id in turns:
                r = turns[task_id]
                if (text, origin, history) != (r["text"], r["origin"], r["history"]):
                    raise Conflict("turn changed")
                return prefs
            turns[task_id] = dict(
                text=text,
                origin=origin,
                history=history,
                at=self.clock(),
                revision=1,
                state="active",
                selected=[p["topic"] for p in prefs],
            )
            return prefs

        return await self._personal(a, capture)

    async def finish(self, a, task_id, result=None, *, success=True):
        await self.guard(a, "private")
        sha = content_hash(result) if result is not None else None

        def finish(s):
            row = s.get("turns", {}).get(task_id)
            if not row:
                return
            if not s.get("auto") or s.get("paused"):
                success_state = "failed"
            else:
                success_state = "completed" if success else "failed"
            if row["state"] != "active":
                if row["state"] != success_state or row["sha256"] != sha:
                    raise Conflict("terminal turn")
                return
            row.update(state=success_state, sha256=sha, revision=row["revision"] + 1)

        await self._personal(a, finish)

    async def turn(self, a, text, respond, *, task_id=None, origin="dialogue"):
        task_id = task_id or uuid4().hex
        prefs = await self.begin(a, task_id, text, origin)
        try:
            result = await invoke(
                respond,
                {
                    "task_id": task_id,
                    "text": text,
                    "preferences": prefs,
                    "skills": await self.methods(a, text, origin, task_id),
                },
            )
        except BaseException:
            await self.finish(a, task_id, success=False)
            raise
        await self.finish(a, task_id, result)
        return result

    async def preview(self, a, ref):
        await self.guard(a, "history", ref=ref)
        row = await invoke(self.read_log, a, ref)
        await self.guard(a, "history", ref=ref)
        if row.get("role") != "user" or row.get("state") != "completed" or row.get("owner") != a.owner:
            raise Denied("history")
        return {"ref": ref, "proof": digest(a.owner, ref, row), "text": row["text"], "origin": row["origin"]}

    async def select_history(self, a, ref, proof):
        item = await self.preview(a, ref)
        if item["proof"] != proof:
            raise Stale(ref)
        task = digest(a.owner, ref)
        await self.begin(a, task, item["text"], item["origin"], history=dict(ref=ref, proof=proof))
        await self.finish(a, task)
        return task

    def start(self, a, interval=15):
        return self.poll(lambda: self.collect(a), interval)

    async def collect(self, a, limit=100):
        s = await self.personal(a)
        if not s.get("auto") or s.get("paused"):
            return []
        for task, row in s.get("turns", {}).items():
            if row["state"] != "completed":
                continue
            if row["history"]:
                h = row["history"]
                try:
                    valid = (await self.preview(a, h["ref"]))["proof"] == h["proof"]
                except (Denied, KeyError):
                    valid = False
                if not valid:
                    await self.revoke(a, task)
                    continue
            if not self.extractor or "signals" in row or limit <= 0:
                continue
            limit -= 1
            extracted = await invoke(self.extractor, {"text": row["text"], "origin": row["origin"]})
            signals = [Signal.model_validate(v) for v in extracted]
            check_payload(a, [x.model_dump() for x in signals])
            await self.guard(a, "private")

            def save(state, task=task, row=row, signals=signals):
                if state.get("epoch") != s.get("epoch") or state["turns"].get(task) != row:
                    raise Stale(task)
                state["turns"][task]["signals"] = [
                    p.model_dump()
                    for p in signals
                    if p.quote in row["text"] and p.topic not in row.get("forgotten", [])
                ]
                consolidate(state, self.clock())

            await self._personal(a, save)
        return await self.suggestions(a)

    async def suggestions(self, a):
        s = await self.personal(a)
        consolidate(s, self.clock())
        return list(s["proposals"].values())

    async def decide(self, a, id, proof, accept):
        await self.guard(a, "private")

        def update(s):
            consolidate(s, self.clock())
            g = s["proposals"].get(id)
            if not g or g["proof"] != proof or s.get("paused"):
                raise Stale(id)
            if accept is True:
                p = g["preference"]
                s.setdefault("memories", {})[p["topic"]] = dict(
                    preference=p, explicit=False, revision=1, sources=list(g["sources"])
                )
            s.setdefault("resolved", []).append(id)
            consolidate(s, self.clock())

        await self._personal(a, update)

    async def revoke(self, a, task_id):
        await self.guard(a, "private")

        def remove(s):
            s.get("turns", {}).pop(task_id, None)
            s.setdefault("revoked", []).append(task_id)
            s["memories"] = {
                k: v for k, v in s.get("memories", {}).items() if task_id not in v.get("sources", [])
            }
            consolidate(s, self.clock())

        await self._personal(a, remove)
        await self._invalidate(a, task_id)

    async def _update_evidence(self, a, task_id, revision, **changes):
        await self.guard(a, "private")

        def change(s):
            row = s["turns"][task_id]
            if row["state"] != "completed" or row["revision"] != revision or row["history"]:
                raise Stale(task_id)
            row.update(changes, revision=revision + 1)
            return row

        return await self._personal(a, change)

    async def feedback(self, a, task_id, revision, *, displayed, applied):
        return await self._update_evidence(a, task_id, revision, displayed=displayed, applied=applied)

    async def adopt(self, a, task_id, revision, sha256):
        row = (await self.personal(a))["turns"][task_id]
        if not sha256 or sha256 != row["sha256"]:
            raise Conflict("delivery hash")
        changed = await self._update_evidence(a, task_id, revision, adopted=True)
        if changed.get("assessment"):
            await self._record_trial(a, task_id, changed)
        return changed

    async def attest(self, a, verifier, task_id, revision, assessment):
        from .skills import Assessment

        x = Assessment.model_validate(assessment)
        if a.scope != verifier.scope or a.owner == verifier.owner:
            raise Denied("independent verifier required")
        row = (await self.personal(a))["turns"][task_id]
        if row["sha256"] != x.sha256 or not x.sha256:
            raise Conflict("delivery hash")
        await self.guard(verifier, "attest", task_id=task_id, sha256=x.sha256)
        changed = await self._update_evidence(
            a, task_id, revision, assessment=x.model_dump(), verifier=verifier.owner
        )
        if row.get("assessment"):
            await self._invalidate(a, task_id)
        await self._record_trial(a, task_id, changed)
        return changed

    async def refresh(self, a, task_id):
        row = (await self.personal(a))["turns"][task_id]
        receipt = await invoke(self.read_evidence, a, task_id)
        if not receipt or receipt.get("sha256") != row["sha256"] or receipt.get("revoked"):
            return await self.withdraw(a, task_id, row["revision"])
        return await self.attest(a, receipt["verifier"], task_id, row["revision"], receipt["assessment"])

    async def withdraw(self, a, task_id, revision):
        await self._update_evidence(a, task_id, revision, assessment=None, adopted=False)
        await self._invalidate(a, task_id)
