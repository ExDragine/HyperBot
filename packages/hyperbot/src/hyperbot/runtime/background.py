"""Durable scheduling of full runs, including review and delivery."""

from __future__ import annotations

from abc import ABC, abstractmethod

from ..core import AccessContext, Component, Conflict, Stale, check_payload, digest
from ..supervisor.models import Objective, Rule


class Background(Component, ABC):
    @abstractmethod
    async def _process_job(self, a, payload, validate): ...

    async def _queue(self, a, fn=None):
        return await self.storage.apply("tasks", digest("runtime.jobs", a.owner), fn)

    async def submit(
        self,
        *,
        access: AccessContext,
        request_id: str,
        objective: str,
        deadline: float,
        evidence=(),
        requires=None,
        revision=1,
        origin="dialogue",
        simple=False,
        due=None,
    ) -> str:
        """Persist work without starting the planner. The host supplies fresh access on every poll."""
        a = access
        rules = [Rule.model_validate(rule).model_dump() for rule in evidence]
        goal = Objective(
            id=request_id,
            text=objective,
            revision=revision,
            requires=requires if requires is not None else [r["id"] for r in rules],
            simple=simple,
        )
        if goal.id != request_id or origin not in ("workbench", "dialogue"):
            raise ValueError("request")
        if deadline <= (self.clock() if due is None else due):
            raise ValueError("deadline")
        payload = dict(
            request_id=request_id,
            objective=goal.text,
            revision=revision,
            evidence=rules,
            requires=goal.requires,
            origin=origin,
            simple=simple,
            background=True,
            deadline=deadline,
        )
        check_payload(a, payload)
        task_id = digest(request_id, revision)
        signature = digest(payload, due)
        await self.guard(a, "schedule", task_id=task_id, signature=signature, until=deadline)

        def accept(s):
            if task_id in s:
                if s[task_id]["signature"] != signature:
                    raise Conflict("job changed")
                return
            for row in s.values():
                prior = row["input"]
                if prior["request_id"] != request_id:
                    continue
                if prior["revision"] > revision:
                    raise Stale("old goal")
                if row["state"] not in ("delivered", "expired", "cancelled"):
                    row.update(state="superseded", lease=None)
            s[task_id] = dict(
                input=payload,
                signature=signature,
                state="queued",
                due=self.clock() if due is None else due,
                lease=None,
            )

        await self._queue(a, accept)
        return task_id

    async def jobs(self, a: AccessContext):
        await self.guard(a, "list")
        return {
            k: {"state": r["state"], "due": r["due"], "request_id": r["input"]["request_id"]}
            for k, r in (await self._queue(a)).items()
        }

    async def cancel_job(self, a: AccessContext, task_id: str):
        await self.guard(a, "cancel", task_id=task_id)

        def cancel(s):
            row = s[task_id]
            if row["state"] in ("delivered", "superseded", "expired"):
                raise Conflict("terminal job")
            row.update(state="cancelled", lease=None)

        await self._queue(a, cancel)

    async def wake(self, a: AccessContext, task_id: str):
        await self.guard(a, "resume", task_id=task_id)

        def update(s):
            row = s[task_id]
            if row["state"] not in ("waiting", "blocked", "paused", "ready", "unconfirmed"):
                raise Conflict("not suspended")
            row.update(state="queued", due=self.clock())

        await self._queue(a, update)

    def _claim_due(self, s, lease):
        now = self.clock()
        for key, row in sorted(s.items(), key=lambda pair: pair[1]["due"]):
            if row["state"] not in ("queued", "running") or row["due"] > now:
                continue
            if now >= row["input"]["deadline"]:
                row.update(state="expired", lease=None)
                continue
            row["state"] = "running"
            lease.claim(row)
            return key, row["input"]
        return None

    async def tick(self, a: AccessContext):
        await self.guard(a, "claim")
        from ..core.lease import Lease

        lease = Lease(self.clock, 60, field="due")

        item = await self._queue(a, lambda s: self._claim_due(s, lease))
        if not item:
            return None
        key, payload = item

        async def validate():
            row = (await self._queue(a))[key]
            lease.active(row, key, payload["deadline"])

        def finish(s, state, delay=0):
            row = s[key]
            lease.active(row, key)
            row.update(state=state, due=self.clock() + delay, lease=None)

        async def renew():
            await self._queue(a, lambda s: lease.claim(lease.active(s[key], key, payload["deadline"])))

        async def step():
            await validate()
            return await self._process_job(a, payload, validate)

        try:
            result = await lease.run(step, renew)
            state = result.delivery if result.execution == "completed" else result.execution
            if state == "running":
                state = "queued"
            await self._queue(a, lambda s: finish(s, state, 1 if state == "queued" else 0))
            return result
        except Exception:
            await self._queue(a, lambda s: finish(s, "blocked"))
            raise

    async def drain(self, a: AccessContext, limit: int = 32):
        results = []
        for _ in range(limit):
            result = await self.tick(a)
            if not result:
                break
            results.append(result)
        return results

    def start(self, a: AccessContext, interval: float = 15):
        return self.poll(lambda: self.drain(a), interval)
