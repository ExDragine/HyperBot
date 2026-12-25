"""Evidence sessions and content-bound submission."""

from __future__ import annotations

import asyncio
import time
from uuid import uuid4

from pydantic_ai.exceptions import AgentRunError, ModelContextWindowExceededError, ModelTimeoutError
from pydantic_ai_harness import GuardrailResult, OutputGuardrail

from ..core import Component, Conflict, Denied, Stale, canonical, check_payload, digest, invoke
from ..core.delivery import submit_once
from .models import Objective, Review, Rule, Verdict, closure, effects, gate_batch, normalize, stamp
from .pool import ReviewPool


class ResearchSupervisor(Component):
    MAX_CANDIDATE_BYTES = 65536

    def __init__(
        self,
        *,
        model=None,
        reviewer=None,
        readers=None,
        mode="enforce",
        policy_version="1",
        pool=None,
        debounce=0.25,
        deadline=15,
        wait=1.5,
        total_wait=3,
        count_tokens=None,
        review_input_limit: int | None = None,
        **kwargs,
    ):
        if review_input_limit is not None and (type(review_input_limit) is not int or review_input_limit < 1):
            raise ValueError("review_input_limit")
        super().__init__(**kwargs)
        if mode not in ("enforce", "shadow"):
            raise ValueError("mode")
        self.mode = mode
        self.policy_version = policy_version
        if model is not None:
            if reviewer is not None:
                raise ValueError("Choose reviewer or model")
            from ..adapters.pydantic_ai import as_model

            provider = as_model(model)
            reviewer = provider.callback("reviewer")
            self.policy_version = digest(policy_version, provider.name)
        self.reviewer = reviewer
        self.readers = dict(readers or {})
        self.pool = pool or ReviewPool()
        self.debounce, self.deadline, self.wait, self.total_wait = debounce, deadline, wait, total_wait
        self.count_tokens = count_tokens or (lambda text: len(text.encode()))
        self.review_input_limit = review_input_limit

    async def open(self, a, objective, catalog=(), *, section=None):
        goal = Objective.model_validate(objective)
        check_payload(a, goal.model_dump())
        rules = [Rule.model_validate(x) for x in catalog]
        mapping = {r.id: r for r in rules}
        if len(mapping) != len(rules):
            raise Conflict("duplicate rule")
        closure(mapping, mapping)
        required = closure(mapping, goal.requires)
        await self.guard(a, "audit", objective=goal.id)
        key = digest(a.owner, goal.id, section)
        binding = digest(
            key, goal.model_dump(), [x.model_dump() for x in rules], self.policy_version, self.mode
        )
        epoch = uuid4().hex

        def begin(s):
            if s.get("revision", 0) > goal.revision:
                raise Stale("objective")
            if s.get("revision") != goal.revision:
                s.clear()
                s.update(
                    binding=binding,
                    revision=goal.revision,
                    required=required,
                    facts={},
                    seq=0,
                    log=[],
                    pending={},
                    failures={},
                    calls=dict(initial=0, delta=0, final=0),
                    usage=dict(input=0, output=0),
                    reviewed=False,
                    dirty=False,
                    wait=0,
                    history=[],
                    research=not goal.simple or bool(required),
                    outputs=[],
                    repairs=0,
                )
            if s["binding"] != binding:
                raise Conflict("increase objective revision")
            s["epoch"] = epoch
            if s["pending"]:
                s["permit"] = None
            s.setdefault("permit", None)
            for item in s["pending"].values():
                s["facts"].pop(item["key"], None)
                s["dirty"] = True
            s["pending"] = {}

        await self.storage.apply("supervisor", key, begin)
        return Session(self, a, key, epoch, goal, mapping)

    async def sections(self, a, objective, catalog, parts):
        goal = Objective.model_validate(objective)
        return {
            name: await self.open(
                a, goal.model_copy(update={"requires": goal.requires + list(keys)}), catalog, section=name
            )
            for name, keys in parts.items()
        }

    async def replay(self, a, objective, catalog, events, candidate, *, receipt):
        async with ResearchSupervisor(
            reviewer=self.reviewer,
            authorize=self.authorize,
            mode="shadow",
            clock=self.clock,
            count_tokens=self.count_tokens,
            review_input_limit=self.review_input_limit,
        ) as offline:
            session = await offline.open(a, objective, catalog)
            for e in events:
                await session.append(e["type"], e.get("data", {}), receipt=receipt)
            return await session.check(candidate)

    async def benchmark_replay(self, a, samples):
        counts = {"false_pass": 0, "false_block": 0, "correct": 0}
        start = time.monotonic()
        for sample in samples:
            verdict = await self.replay(a, **sample["input"])
            counts[
                "correct"
                if verdict.allowed == sample["expected"]
                else "false_pass"
                if verdict.allowed
                else "false_block"
            ] += 1
        return {**counts, "seconds": time.monotonic() - start}


class Session:
    def __init__(self, host, a, key, epoch, goal, catalog):
        self.host, self.a, self.key, self.epoch, self.goal, self.catalog = host, a, key, epoch, goal, catalog
        self.lock = asyncio.Lock()
        self.binding = None
        self.timer = None

    async def _guard(self):
        await self.host.guard(self.a, "audit", objective=self.goal.id)
        if self.binding and await invoke(self.binding[1]) is not True:
            raise Denied("journal access")

    def _current(self, s):
        if s.get("epoch") != self.epoch:
            raise Stale("session")

    async def _db(self, fn=None):
        await self._guard()

        def update(s):
            self._current(s)
            if fn is None:
                raise ValueError("mutation")
            return fn(s)

        s = await self.host.storage.apply("supervisor", self.key, update if fn else None)
        if fn is None:
            self._current(s)
        return s

    def _gaps(self, s):
        return [k for k in s["required"] if s["facts"].get(k, {}).get("status") != "verified"]

    async def progress(self):
        s = await self._db()
        return {
            k: s[k] for k in ("required", "calls", "usage", "history", "wait", "seq", "repairs", "outputs")
        } | dict(missing=self._gaps(s), pending=list(s["pending"]), hold=s.get("hold"))

    def attach(self, journal, allowed, receipt, *, classify, flush=None):
        self.binding = (journal, allowed, receipt, classify, flush)

    @staticmethod
    async def _journal_end(journal, s, cursor):
        end = journal.seq
        if end < cursor:
            raise Stale("journal truncated")
        if cursor:
            tail = await journal.read_events(cursor - 1, cursor)
            if len(tail) != 1 or digest(tail[0]) != s.get("tail"):
                raise Stale("journal changed")
        return end

    async def sync(self):
        if not self.binding:
            return
        journal, _, provider, classify, flush = self.binding
        await self._guard()
        if flush:
            await invoke(flush)
        while True:
            s = await self._db()
            cursor = s.get("cursor", 0)
            end = await self._journal_end(journal, s, cursor)
            if end == cursor:
                return
            rows = await journal.read_events(cursor, min(end, cursor + 128))
            if not rows:
                raise Stale("journal gap")
            for row in rows:
                if row["seq"] != cursor:
                    raise Stale("journal gap")
                data = row.get("data", {}).copy()
                if row["type"] == "call":
                    data["key"] = await invoke(classify, data)
                if row["type"] == "batch":
                    data["kinds"] = [await invoke(classify, call) for call in data["calls"]]
                    data["kinds"] = ["read" if k in self.catalog else k for k in data["kinds"]]
                await self.append(row["type"], data, receipt=provider, external=row)
                cursor += 1

    def _apply_call(self, state, data, seq):
        key = data["key"]
        if key not in self.catalog or data["call_id"] in state["pending"]:
            raise Conflict("invalid call")
        state["pending"][data["call_id"]] = dict(
            key=key, seq=seq, turn=data.get("turn"), step=data.get("step")
        )
        state["research"] = True
        state["required"] = closure(self.catalog, state["required"] + [key])

    def _apply_result(self, state, data, fact):
        if fact is None:
            raise Conflict("missing receipt")
        key = state["pending"].pop(data["call_id"])["key"]
        if state["facts"].get(key) != fact:
            for dep in list(state["facts"]):
                if dep != key and key in closure(self.catalog, [dep]):
                    del state["facts"][dep]
            state["facts"][key] = fact
            state["dirty"] = True
        state["failures"][key] = 0 if fact["status"] == "verified" else state["failures"].get(key, 0) + 1

    async def _result_fact(self, s, data, receipt):
        pending = s["pending"].get(data["call_id"])
        if (
            not pending
            or pending["seq"] != data["call_seq"]
            or any(pending[k] != data.get(k) for k in ("turn", "step"))
        ):
            raise Conflict("unpaired receipt")
        rule = self.catalog[pending["key"]]
        value = await invoke(receipt, dict(pending), data.copy()) if data.get("ok") is True else None
        fact = normalize(rule, value)
        check_payload(self.a, fact)
        return fact

    async def append(self, event, data, *, receipt=None, external=None):
        s = await self._db()
        seq = external["seq"] if external is not None else s["seq"]
        fact = await self._result_fact(s, data, receipt) if event == "result" else None

        def apply(state):
            if state["seq"] != s["seq"]:
                raise Stale("concurrent event")
            if external is not None:
                if state.get("cursor", 0) != seq:
                    raise Stale("cursor")
                state.update(cursor=seq + 1, tail=digest(external))
            if event == "batch":
                gate_batch(data["kinds"])
            elif event == "call":
                self._apply_call(state, data, seq)
            elif event == "result":
                self._apply_result(state, data, fact)
            elif event in ("goal-change", "user-message"):
                state["hold"] = "GOAL_CHANGED"
            elif event not in ("step-end", "turn-end", "milestone"):
                raise Conflict("event")
            state["permit"] = None
            state["log"].append([state["seq"], event, digest(data)])
            state["seq"] += 1
            return seq

        return await self._db(apply)

    def _ordered_reads(self, s, keys):
        wanted = closure(self.catalog, self._gaps(s) if keys is None else keys)
        if len(wanted) > 32:
            raise Conflict("batch limit")
        if keys is None:
            wanted = [k for k in wanted if k in self._gaps(s)]
        ordered = []
        while wanted:
            batch = [k for k in wanted if not set(self.catalog[k].depends_on).intersection(wanted)]
            if not batch:
                raise Conflict("cyclic dependencies")
            ordered.extend(batch)
            wanted = [k for k in wanted if k not in batch]
        return ordered

    async def collect(self, keys=None):
        s = await self._db()
        ordered = self._ordered_reads(s, keys)
        for key in ordered:
            if (
                s["facts"].get(key, {}).get("status") in ("denied", "revoked")
                or s["failures"].get(key, 0) >= 3
            ):
                raise Denied(key)
            if key not in self.host.readers:
                raise Conflict("missing reader")
            await self.host.guard(self.a, "evidence", key=key)
        out = []
        for n in range(0, len(ordered), 4):
            calls = []
            for key in ordered[n : n + 4]:
                id = uuid4().hex
                seq = await self.append("call", dict(key=key, call_id=id))
                calls.append((key, id, seq))

            async def read(key):
                rule = self.catalog[key]
                try:
                    async with asyncio.timeout(30):
                        await self.host.guard(self.a, "evidence", key=key)
                        return normalize(rule, await invoke(self.host.readers[key], rule.model_dump()))
                except Exception:
                    return dict(
                        source=rule.source, version=rule.version, range=rule.range, status="transient"
                    )

            facts = await asyncio.gather(*(read(c[0]) for c in calls))
            for (key, id, seq), fact in zip(calls, facts, strict=True):
                await self.host.guard(self.a, "evidence", key=key)
                await self.append(
                    "result", dict(call_id=id, call_seq=seq, ok=True), receipt=lambda *_, fact=fact: fact
                )
                out.append(fact)
        if ordered:
            await self.append("step-end", {})
        return out

    async def repair_once(self):
        def claim(s):
            gaps = self._gaps(s)
            if not gaps or s["repairs"] or s.get("hold") or s["pending"]:
                return []
            if any(
                k not in self.host.readers
                or s["facts"].get(k, {}).get("status") in ("denied", "revoked", "conflict")
                for k in gaps
            ):
                return []
            s["repairs"] += 1
            return gaps

        gaps = await self._db(claim)
        if not gaps:
            return False
        await self.collect()
        return True

    async def summarize(self):
        s = await self._db()
        if self._gaps(s):
            raise Conflict("missing evidence")
        return self._render(s)

    def _render(self, s):
        return "\n".join(f"[{k} / {s['facts'][k]['ref']}] {s['facts'][k]['summary']}" for k in s["required"])

    def _barrier(self, s):
        if s.get("hold"):
            return s["hold"]
        if s["pending"]:
            return "EVIDENCE_PENDING"
        if not s["research"]:
            return None
        if not s["required"]:
            return "NO_REQUIREMENTS"
        if self._gaps(s):
            return "EVIDENCE_MISSING"
        if s["dirty"] or not s["reviewed"]:
            return "REVIEW_REQUIRED"
        return None

    async def _run_reviewer(self, packet, s, final, kind, text):
        host = self.host
        if host.reviewer:
            async with host.pool.slot(self.a.scope, final):
                async with asyncio.timeout(host.deadline):
                    return Review.model_validate(await invoke(host.reviewer, packet))
        return Review(passed=not final or (kind == "publish" and text == self._render(s)))

    def _review_packet(self, s, phase, kind, text):
        packet = dict(
            phase=phase,
            objective=self.goal.text,
            required=s["required"],
            missing=self._gaps(s),
            facts={k: v for k, v in s["facts"].items() if k in s["required"]},
            catalog=list(self.catalog),
        )
        if phase == "final":
            packet["candidate"] = dict(kind=kind, text=text)
        return packet

    async def _review(self, s, phase, kind, text):
        host = self.host
        final = phase == "final"
        limit, max_in, max_out = {
            "initial": (1, 1200, 240),
            "delta": (2, 1200, 160),
            "final": (1, 2400, 240),
        }[phase]
        # A host can budget the complete packet against its reviewer window. Never
        # truncate a candidate or change the output and per-phase call allowances.
        if host.review_input_limit is not None:
            max_in = host.review_input_limit
        packet = self._review_packet(s, phase, kind, text)
        cost = host.count_tokens(canonical(packet))
        if s["calls"][phase] >= limit:
            return "BUDGET_EXHAUSTED"
        if host.reviewer and cost > max_in:
            return "INPUT_LIMIT"
        expected = stamp(s, kind, text)

        def start(state):
            if stamp(state, kind, text) != expected:
                raise Stale("review")
            state["calls"][phase] += 1
            state["usage"]["input"] += cost

        await self._db(start)
        review = await self._run_reviewer(packet, s, final, kind, text)
        output = host.count_tokens(canonical(review.model_dump()))
        if output > max_out:
            return "OUTPUT_LIMIT"

        def finish(state):
            if stamp(state, kind, text) != expected:
                raise Stale("review")
            state["usage"]["output"] += output
            state["history"].append(dict(phase=phase, passed=review.passed, hash=expected))
            state["required"] = closure(self.catalog, state["required"] + review.require)
            state.update(reviewed=True, dirty=False)
            if not review.passed and not self._gaps(state):
                state["hold"] = "REVIEW_DENIED"
                return state["hold"]
            if final and review.passed and not self._barrier(state):
                state["permit"] = stamp(state, kind, text)
            return None

        return await self._db(finish)

    async def _evaluate(self, kind, text):
        s = await self._db()
        if s.get("hold") or s["pending"]:
            return self._barrier(s)
        if not s["research"] and kind == "publish":
            await self._db(
                lambda state: (
                    state.update(permit=stamp(state, kind, text)) if state["seq"] == s["seq"] else None
                )
            )
            return None
        if not s["research"]:
            await self._db(lambda state: state.update(research=True))
            s = await self._db()
        if s["permit"] == stamp(s, kind, text):
            return None
        if not s["reviewed"] or s["dirty"]:
            error = await self._review(s, "delta" if s["reviewed"] else "initial", kind, text)
            if error:
                return error
            s = await self._db()
        return self._barrier(s) or await self._review(s, "final", kind, text)

    async def check(self, text, kind="publish"):
        check_payload(self.a, text)
        if kind not in effects or not text.strip() or len(text.encode()) > self.host.MAX_CANDIDATE_BYTES:
            raise ValueError("candidate")
        async with self.lock:
            await self.sync()
            s = await self._db()
            start = time.monotonic()
            remaining = min(self.host.wait, self.host.total_wait - s["wait"])
            try:
                async with asyncio.timeout(max(0, remaining)):
                    error = await self._evaluate(kind, text)
            except (TimeoutError, ModelTimeoutError):
                error = "REVIEW_TIMEOUT"
            except ModelContextWindowExceededError:
                error = "REVIEW_CONTEXT_LIMIT"
            except Stale:
                error = "STALE_REVIEW"
            except (ValueError, ConnectionError, AgentRunError):
                error = "REVIEW_UNAVAILABLE"
            elapsed = time.monotonic() - start
            await self._db(lambda state: state.update(wait=state["wait"] + elapsed))
            await self.sync()
            s = await self._db()
            permit = stamp(s, kind, text)
            error = error or self._barrier(s)
            ok = not error and s["permit"] == permit
            return Verdict(
                allowed=ok,
                code="OK" if ok else error or "STALE_REVIEW",
                missing=self._gaps(s),
                permit=permit if ok else None,
                mode=self.host.mode,
            )

    async def review_candidate(self, text: str) -> Verdict:
        """Review exact text and attempt at most one authorized evidence repair per objective."""
        verdict = await self.check(text)
        if not verdict.allowed and verdict.code == "EVIDENCE_MISSING":
            try:
                if await self.repair_once():
                    return await self.check(text)
            except (Denied, Conflict):
                return Verdict(
                    allowed=False,
                    code="REPAIR_BLOCKED",
                    missing=(await self.progress())["missing"],
                    mode=self.host.mode,
                )
        return verdict

    def output_guardrail(self) -> OutputGuardrail:
        """Attach to a non-streaming Agent.run for this objective. Does not deliver."""

        async def screen(output: object) -> GuardrailResult:
            if not isinstance(output, str) or not output.strip():
                return GuardrailResult.block("Text output required")
            verdict = await self.review_candidate(output)
            if verdict.allowed or self.host.mode == "shadow":
                return GuardrailResult.allow()
            return GuardrailResult.block(verdict.code)

        return OutputGuardrail(guard=screen)

    def _commit_local(self, s, validate, operation, text):
        validate(s)
        from ..core import Receipt

        key = digest(self.key, operation)
        for row in s["outputs"]:
            if row["key"] == key and row["text"] != text:
                raise Conflict("operation changed")
        if not any(r["key"] == key for r in s["outputs"]):
            s["outputs"].append(dict(key=key, text=text))
        return Receipt(key=key, confirmed=True)

    async def commit(self, text, permit, operation, delivery=None, kind="publish"):
        async def guard():
            await self._guard()
            await self.sync()
            for key in (await self._db())["required"]:
                await self.host.guard(self.a, "evidence", key=key)
            await self.host.guard(self.a, "deliver", objective=self.goal.id, kind=kind)

        def validate(s):
            self._current(s)
            if self.binding and self.binding[0].seq != s.get("cursor", 0):
                raise Stale("new events")
            if not permit or self._barrier(s) or s["permit"] != permit or stamp(s, kind, text) != permit:
                raise Denied("invalid permit")

        if delivery is None:
            if kind != "publish":
                raise Denied("destination required")
            await guard()

            return await self._db(lambda s: self._commit_local(s, validate, operation, text))
        return await submit_once(
            self.host.storage,
            "supervisor",
            self.key,
            digest(self.goal.revision, kind, operation),
            text,
            delivery,
            validate,
            guard,
        )

    async def submit_once(self, text, operation, delivery=None, kind="publish"):
        verdict = await self.check(text, kind)
        if not verdict.allowed:
            return verdict, None
        return verdict, await self.commit(text, verdict.permit, operation, delivery, kind)

    async def publish(self, chunks, operation, delivery=None):
        return await self.submit_once("".join(chunks), operation, delivery)

    async def stream_simple(self, chunks, send):
        await self.sync()
        state = await self._db()
        if state["research"] or self._barrier(state):
            raise Denied("not sealed")
        for chunk in chunks:
            await self.sync()
            if (await self._db())["seq"] != state["seq"]:
                raise Stale("input changed")
            await self.host.guard(self.a, "deliver", objective=self.goal.id, kind="publish")
            await invoke(send, chunk)

    async def guard_batch(self, intents):
        """Validate the whole batch before launching any parallel bodies."""
        await self.sync()
        state = await self._db()
        gate_batch([i["kind"] for i in intents])
        for intent in intents:
            kind = intent["kind"]
            if kind == "read":
                key = intent["key"]
                if (
                    key not in self.catalog
                    or state["failures"].get(key, 0) >= 3
                    or state["facts"].get(key, {}).get("status") in ("revoked", "denied")
                ):
                    raise Denied("unavailable evidence")
                await self.host.guard(self.a, "evidence", key=key)
            elif kind in effects:
                permit = intent.get("permit")
                if (
                    self._barrier(state)
                    or not permit
                    or state["permit"] != permit
                    or permit != stamp(state, kind, intent["text"])
                ):
                    raise Denied("invalid permit")
        if self.binding and self.binding[0].seq != state.get("cursor", 0):
            raise Stale("pending journal")
        return True

    async def guarded(self, kind, text, operation, channel):
        """Keep host authorization authoritative even when only observing review."""
        if kind not in effects:
            raise Denied(kind)
        await self.host.guard(self.a, "deliver", objective=self.goal.id, kind=kind)
        if self.host.mode == "enforce":
            return await self.submit_once(text, operation, channel, kind)
        verdict = await self.check(text, kind)
        await self._guard()
        await self.host.guard(self.a, "deliver", objective=self.goal.id, kind=kind)
        return verdict, await invoke(channel.send, text, operation)

    def notice(self):
        if self.timer and not self.timer.done():
            return self.timer

        async def review():
            await asyncio.sleep(self.host.debounce)
            async with self.lock:
                await self.sync()
                s = await self._db()
                if (
                    s["research"]
                    and not s["pending"]
                    and not s.get("hold")
                    and (not s["reviewed"] or s["dirty"])
                ):
                    return await self._review(s, "delta" if s["reviewed"] else "initial", "publish", "")
            return None

        self.timer = asyncio.create_task(review())
        self.host._loops.add(self.timer)
        self.timer.add_done_callback(self.host._loops.discard)
        return self.timer
