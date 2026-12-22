"""Orchestrate a recoverable task, one evidence repair and optional delivery."""

from __future__ import annotations

from ..core import AccessContext, Conflict, Denied, Key, Model, Receipt, Stale, Unconfirmed, digest
from ..supervisor.models import Objective, Rule, Verdict
from .background import Background

ModelUsage = dict[str, int | str]


class RunResult(Model):
    request_id: Key
    task_id: Key
    revision: int
    execution: str
    review: Verdict | None = None
    delivery: str = "not_sent"
    learning: str = "disabled"
    candidate: str | None = None
    receipt: Receipt | None = None
    usage: dict[str, int | ModelUsage | dict[str, ModelUsage]]
    questions: list[dict]
    reason: str = ""


class HyperBot(Background):
    def __init__(self, *, agent, supervisor, authorize, learning=None, storage=None, delivery=None, **kwargs):
        super().__init__(storage=storage, authorize=authorize, **kwargs)
        self.agent, self.supervisor, self.learning, self.delivery = agent, supervisor, learning, delivery
        self._sessions = {}
        self.agent.context_guard = self._context_guard
        for module in (agent, supervisor, learning):
            if module is None:
                continue
            if module.owned:
                module.storage = self.storage
                module.owned = False
            if module.authorize is None:
                module.authorize = authorize

    @property
    def runs(self):
        return self.agent.runs

    @classmethod
    def from_models(
        cls,
        *,
        model,
        review_model,
        authorize,
        learning_model=None,
        readers=None,
        tools=None,
        members=None,
        lookup=None,
        mode="observe",
        **kwargs,
    ):
        """Compose native runs with separately scoped verification, review and learning."""
        from ..atlas import Atlas
        from ..learning import ContinuousLearning
        from ..supervisor import ResearchSupervisor

        return cls(
            agent=Atlas(
                model=model, review_model=review_model, tools=tools, members=members, lookup=lookup, mode=mode
            ),
            supervisor=ResearchSupervisor(model=review_model, readers=readers),
            learning=ContinuousLearning(model=learning_model) if learning_model is not None else None,
            authorize=authorize,
            **kwargs,
        )

    async def _context_guard(self, a, task, context):
        job = (await self._queue(a)).get(task.id)
        if job and job["state"] in ("cancelled", "superseded", "expired"):
            raise Denied("inactive job")
        if not self.learning or "origin" not in context:
            return
        await self.learning.validate_context(a, task.objective, task.id, context)

    async def close(self):
        await self.stop_polling()
        for module in (self.agent, self.supervisor, self.learning):
            if module:
                await module.close()
        self._sessions.clear()
        await super().close()

    async def _process_job(self, a, payload, validate):
        return await self.run(access=a, **payload, _before_commit=validate)

    async def _learning_context(self, a, task_id, objective, origin):
        old = await self.agent._db(a)
        record = old.get("tasks", {}).get(task_id)
        context = record["context"] if record else {}
        learning = "disabled"
        if self.learning:
            try:
                if not record:
                    prefs = await self.learning.begin(a, task_id, objective, origin)
                    methods = await self.learning.methods(a, objective, origin, task_id)
                    context = {"preferences": prefs, "skills": methods, "origin": origin}
                personal = await self.learning.personal(a)
                if task_id in personal.get("turns", {}):
                    learning = "pending"
            except Denied:
                if context:
                    raise
        return context, learning

    async def _review_task(self, a, task, context, goal, rules, result):
        if context:
            await self._context_guard(a, task, context)
        if goal.simple and task.history:
            goal = goal.model_copy(update={"simple": False})
        session = await self.supervisor.open(a, goal, rules)
        self._sessions[(a.owner, result.task_id)] = session
        review = await session.review_candidate(task.result)
        progress = await session.progress()
        result = result.model_copy(
            update=dict(
                review=review,
                candidate=task.result if review.allowed else None,
                usage={**result.usage, **progress["usage"], "repairs": progress["repairs"]},
                reason="" if review.allowed else review.code,
                delivery="ready" if review.allowed else "paused",
            )
        )
        return result, review

    async def _bind_request(self, a, request_id, revision, binding):
        def bind(s):
            if revision < s.get("revision", 0):
                raise Stale("old goal")
            if revision == s.get("revision") and s["binding"] != binding:
                raise Conflict("request changed")
            s.update(binding=binding, revision=revision)

        await self.storage.apply("tasks", digest(a.owner, request_id), bind)

    async def run(
        self,
        *,
        access: AccessContext,
        request_id: str,
        objective: str,
        evidence=(),
        requires=None,
        revision=1,
        origin="dialogue",
        simple=False,
        background=False,
        deadline=None,
        delivery=None,
        _before_commit=None,
    ) -> RunResult:
        a = access
        await self.guard(a, "run", request_id=request_id)
        rules = [Rule.model_validate(r) for r in evidence]
        goal = Objective(
            id=request_id,
            text=objective,
            requires=[r.id for r in rules] if requires is None else requires,
            revision=revision,
            simple=simple,
        )
        if request_id != goal.id:
            raise ValueError("request ID whitespace")
        task_id = digest(request_id, revision)
        binding = digest(goal.model_dump(), [r.model_dump() for r in rules], origin, background, deadline)

        await self._bind_request(a, request_id, revision, binding)
        context, learning = await self._learning_context(a, task_id, objective, origin)
        task = await self.agent.submit(
            a, task_id, objective, notify="none", context=context, delegated=background, deadline=deadline
        )
        if task.status in {"queued", "running"}:
            await self.agent.drain(a, task_id)
            task = await self.agent.get(a, task_id)
        usage = {"steps": task.calls}
        if self.agent.model is not None:
            usage.update((await self.agent.trace(a, task_id))["harness_usage"])
        result = RunResult(
            request_id=request_id,
            task_id=task_id,
            revision=revision,
            execution=task.status,
            learning=learning,
            usage=usage,
            questions=[q.model_dump() for q in task.questions],
            reason=task.reason,
        )
        if task.status != "completed" or task.result is None:
            if self.learning and learning == "pending" and task.status in {"failed", "cancelled", "expired"}:
                await self.learning.finish(a, task_id, success=False)
                result = result.model_copy(update={"learning": "failed"})
            return result
        result, review = await self._review_task(a, task, context, goal, rules, result)
        channel = delivery or self.delivery
        if review.allowed and channel:
            if _before_commit:
                await _before_commit()
            return await self.commit(a, result, channel)
        return result

    async def session(self, access, task_id):
        await self.guard(access, "audit", task_id=task_id)
        return self._sessions[(access.owner, task_id)]

    async def commit(self, access, result: RunResult, delivery=None) -> RunResult:
        if not result.review or not result.review.allowed or not result.candidate:
            raise Denied("unapproved")
        session = await self.session(access, result.task_id)
        if session.goal.id != result.request_id or result.revision != session.goal.revision:
            raise Stale("objective")
        binding = await self.storage.apply("tasks", digest(access.owner, result.request_id))
        if binding["revision"] != result.revision:
            raise Stale("old goal")
        queued = (await self._queue(access)).get(result.task_id)
        if queued and (
            queued["state"] in ("superseded", "expired", "cancelled")
            or self.clock() >= queued["input"]["deadline"]
        ):
            raise Stale("expired or superseded")
        channel = delivery or self.delivery
        if not channel:
            raise ValueError("delivery required")
        row = (await self.agent._db(access))["tasks"][result.task_id]
        if row["context"]:
            await self._context_guard(access, await self.agent.get(access, result.task_id), row["context"])
        await self.guard(access, "deliver", task_id=result.task_id)
        try:
            receipt = await session.commit(result.candidate, result.review.permit, result.task_id, channel)
        except (Unconfirmed, ConnectionError, TimeoutError):
            return result.model_copy(update=dict(delivery="unconfirmed"))
        learning = result.learning
        if self.learning and learning == "pending":
            try:
                await self.learning.finish(access, result.task_id, result.candidate)
                learning = "recorded"
            except (Denied, Conflict):
                learning = "unavailable"
        return result.model_copy(update=dict(delivery="delivered", receipt=receipt, learning=learning))
