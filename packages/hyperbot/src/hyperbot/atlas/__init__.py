"""Recoverable task and follow-up service."""

from __future__ import annotations

import asyncio
import builtins
from copy import deepcopy

from ..core import AccessContext, Conflict, Denied, Stale, Unconfirmed, check_payload, digest, invoke
from ..sessions import ChatSession
from .coordinator import Coordinator
from .followup import FollowUp
from .models import Delegate, Task, budget_used, step_adapter, terminal


class Atlas(FollowUp, Coordinator):
    """Run and resume tasks, coordinate delegates, and handle follow-ups."""

    def session(self, a: AccessContext, thread: str = "default") -> ChatSession:
        return ChatSession(self, a, thread)

    def __init__(
        self,
        *,
        model=None,
        harness=None,
        advanced=None,
        review_model=None,
        request_limit=128,
        tool_limit=64,
        planner=None,
        verifier=None,
        executor=None,
        assess=None,
        tools=None,
        members=None,
        lookup=None,
        mode="observe",
        model_version="1",
        lease=30,
        timeout=60,
        inbox=None,
        observers=None,
        source_reader=None,
        daily_limit=0,
        **kwargs,
    ):
        super().__init__(**kwargs)
        if mode not in ("observe", "suggest") or lease <= 0 or timeout <= 0:
            raise ValueError("configuration")
        if model is not None and (planner or executor):
            raise ValueError("Choose a Harness model or a host callback")
        if review_model is not None and verifier:
            raise ValueError("Choose one verification provider")
        if request_limit < 1 or (harness is None and request_limit > 128) or tool_limit < 0:
            raise ValueError("usage limits")
        if harness is not None:
            if any(value is not None for value in (model, planner, executor)) or not verifier:
                raise ValueError("A hosted Harness requires a verifier and exclusive ownership of execution")
            model_version = digest("hosted-v1", model_version, request_limit, tool_limit)
        self.harness = harness
        self.advanced = advanced
        if advanced is not None and harness is None and model is None:
            raise ValueError("Advanced capabilities require a native Harness")
        self.model = None
        self.request_limit, self.tool_limit = request_limit, tool_limit
        verifier, assess, model_version = self._configure_models(
            model, review_model, verifier, assess, members, model_version
        )
        self.context_guard = None
        if daily_limit < 0:
            raise ValueError("daily limit")
        self.daily_limit = daily_limit
        self.source_reader = source_reader
        self.mode = mode
        self.planner, self.verifier, self.executor = planner, verifier, executor
        self.assess, self.lookup = assess, lookup
        self.tools, self.members = dict(tools or {}), dict(members or {})
        self.observers = dict(observers or {})
        self.inbox = inbox
        self.lease, self.timeout = lease, timeout
        if advanced is not None:
            model_version = digest(
                model_version,
                "advanced-v1",
                advanced.judged_tools,
                advanced.sandbox_reads,
                str(advanced.usd_limit),
                advanced.token_limit,
                advanced.max_agent_calls,
                advanced.max_nested_calls,
            )
        self.version = digest(model_version, sorted(self.tools), sorted(self.members), mode)

    def _transition(self, s, r, status, reason=""):
        t = r["task"]
        previous = t["status"]
        if status in terminal:
            r.pop("goal_team", None)
        t.update(status=status, reason=reason, revision=t["revision"] + 1)
        r["lease"] = None
        r["events"].append([self.clock(), status, t["revision"]])
        if s.get("goals"):
            from ..goal_events import observe_task

            observe_task(s, t, previous, self.clock())
        caller = (t.get("run") or {}).get("caller")
        if caller and status in terminal | {"blocked"}:
            parent = s["tasks"].get(caller)
            if parent and t["id"] in parent.get("awaiting", {}):
                name = parent["awaiting"].pop(t["id"])
                parent.setdefault("replies", {}).setdefault(parent["batch"], {})[name] = dict(
                    id=t["id"], status=status, result=(t.get("result") or "")[:3000]
                )
                if not parent["awaiting"] and not parent.get("held") and parent["task"]["status"] == "paused":
                    self._transition(s, parent, "queued")
        notify = r["notify"]
        if (notify != "none" and status in ("waiting", "blocked", "failed", "expired")) or (
            notify == "all" and status == "completed"
        ):
            self._notice(
                s, t["id"], status, reason or t["result"] or str(t["questions"]), r.get("delivery_at", 0)
            )

    @property
    def goal_skills(self):
        from ..goal_skills import GoalSkills

        return GoalSkills(self)

    @property
    def portfolio(self):
        from ..portfolio import GoalPortfolio

        return GoalPortfolio(self)

    @property
    def goals(self):
        from ..goals import GoalManager

        return GoalManager(self)

    @property
    def runs(self):
        from ..runtime.runs import RunEngine

        return RunEngine(self)

    async def submit(self, a: AccessContext, request_id: str, objective: str, **kwargs) -> Task:
        row = await self.prepare(a, request_id, objective, **kwargs)
        return await self._db(a, lambda s: self.enqueue(s, row))

    async def prepare(
        self,
        a: AccessContext,
        request_id: str,
        objective: str,
        *,
        due=None,
        deadline=None,
        delegated=False,
        notify="attention",
        delivery_at=0,
        context=None,
        run=None,
    ) -> dict:
        if notify not in {"none", "attention", "all"}:
            raise ValueError("notify")
        if delegated and deadline is None:
            raise Denied("delegation requires expiry")
        check_payload(a, [objective, context])
        signature = digest(objective, due, deadline, delegated, notify, delivery_at, context)
        if run is not None:
            check_payload(a, run.model_dump())
            signature = digest(signature, run.model_dump())
        await self.guard(a, "submit", task_id=request_id, signature=signature)
        if delegated:
            await self.guard(a, "grant", task_id=request_id, signature=signature, until=deadline)
        t = Task(
            id=request_id,
            run=run,
            status="queued",
            objective=objective,
            due=self.clock() if due is None else due,
            deadline=deadline,
            delegated=delegated,
        )

        if t.id != request_id:
            raise ValueError("request ID whitespace")

        return dict(
            task=t.model_dump(),
            signature=signature,
            notify=notify,
            delivery_at=delivery_at,
            context=context,
            version=self.version,
            lease=None,
            pending=None,
            events=[],
            assignments={},
            retries=0,
            starts=0,
        )

    @staticmethod
    def enqueue(s, row):
        request_id = row["task"]["id"]
        signature = row["signature"]
        tasks = s.setdefault("tasks", {})
        if request_id in s.get("removed", []):
            raise Conflict("removed id")
        if request_id in tasks:
            if tasks[request_id]["signature"] != signature:
                raise Conflict("changed request")
            return Task.model_validate(tasks[request_id]["task"])
        tasks[request_id] = row
        return Task.model_validate(row["task"])

    async def save_waiting(self, a, task_id: str, storage, *, blocked=False):
        """Promote a paused, otherwise transient dialog to a durable owner partition."""
        await self.guard(a, "submit", task_id=task_id)
        row = (await self.storage.apply("tasks", a.owner))["tasks"][task_id]
        expected = "blocked" if blocked else "waiting"
        if not blocked and (row.get("deferred") or {}).get("external"):
            expected = "paused"
        if row["task"]["status"] != expected or row["lease"]:
            raise Conflict("not waiting")

        def save(state):
            tasks = state.setdefault("tasks", {})
            if task_id in tasks or task_id in state.get("removed", []):
                raise Conflict("task already recorded")
            tasks[task_id] = row

        await storage.apply("tasks", a.owner, save)

    async def get(self, a: AccessContext, task_id: str) -> Task:
        await self.guard(a, "inspect", task_id=task_id)
        return Task.model_validate((await self._db(a))["tasks"][task_id]["task"])

    async def list(self, a: AccessContext) -> builtins.list[Task]:
        await self.guard(a, "list")
        return [Task.model_validate(r["task"]) for r in (await self._db(a)).get("tasks", {}).values()]

    async def trace(self, a, task_id):
        await self.guard(a, "inspect", task_id=task_id)
        r = (await self._db(a, item=task_id, fields=("receipts",)))["tasks"][task_id]
        return {
            k: r.get(k, {})
            for k in (
                "events",
                "assignments",
                "harness_usage",
                "plan",
                "step_run",
                "recovery",
                "receipts",
                "stages",
            )
        } | {"budget_rounds": r.get("budget_rounds", [])}

    def _configure_models(self, model, review_model, verifier, assess, members, model_version):
        request_limit, tool_limit = self.request_limit, self.tool_limit
        if model is not None or review_model is not None:
            from ..adapters.pydantic_ai import as_model
            from .harness import Member

            if review_model is not None:
                verifier = as_model(review_model).callback("verifier")
            if model is not None:
                if not verifier:
                    raise ValueError("Independent verifier required")
                if any(not isinstance(m, Member) for m in (members or {}).values()):
                    raise ValueError("Harness members require Member definitions")
                self.model = as_model(model)
                assess = assess or self.model.callback("assess")
                model_version = digest(
                    "harness-v1",
                    model_version,
                    self.model.name,
                    as_model(review_model).name if review_model is not None else None,
                    {k: (as_model(v.model).name, v.description) for k, v in (members or {}).items()},
                    request_limit,
                    tool_limit,
                )
        return verifier, assess, model_version

    def _remove_task(self, s, id, t, owner) -> None:
        if t["status"] not in terminal:
            raise Conflict("active task")
        from ..goals import forget_task

        forget_task(s, id, owner)
        del s["tasks"][id]
        s["artifacts"] = [x for x in s.get("artifacts", []) if x["id"] != id]
        for project in s.get("projects", {}).values():
            for bot in project.get("bots", {}).values():
                bot["episodes"] = [e for e in bot["episodes"] if e["id"] != id]
        s.setdefault("removed", []).append(id)
        s["messages"] = [m for m in s.get("messages", []) if m["task"] != id and m.get("run_id") != id]

    def _answer_task(self, r, answers):
        t = r["task"]
        if not answers:
            raise Conflict("empty answer")
        if (
            t["status"] != "waiting"
            or set(answers) != {q["id"] for q in t["questions"]}
            or not all(isinstance(v, str) and v.strip() for v in answers.values())
        ):
            raise Conflict("question mismatch")
        from .advanced import PLAN_APPROVAL

        if PLAN_APPROVAL in answers:
            if answers != {PLAN_APPROVAL: "批准"}:
                raise Conflict("explicit approval required")
            r["approved_plan"] = t["questions"][0]["question"]
        if any(k.startswith(("action_", "step_")) and v != "批准" for k, v in answers.items()):
            raise Conflict("explicit approval required")
        for question in t["questions"]:
            if question["id"].startswith("action_"):
                r.setdefault("approved_actions", {})[question["id"]] = question["question"]
        t["answers"].update(answers)
        t["questions"] = []

    def _supports_budget_rounds(self, row):
        task = row["task"]
        run = task.get("run") or {}
        return (
            self.harness is not None
            and row["version"] == self.version
            and not row.get("automatic")
            and not row.get("origin_goal")
            and not run.get("caller")
            and not run.get("source")
            and run.get("origin") in {"chat", "background"}
            and (task["deadline"] is None or task["deadline"] > self.clock())
        )

    def _renew_budget(self, row, request_id):
        task = row["task"]
        if not self._supports_budget_rounds(row) or task["questions"]:
            raise Conflict("task does not allow budget renewal")
        rounds = row.setdefault("budget_rounds", [])
        if not request_id or any(item["id"] == request_id for item in rounds):
            raise Conflict("duplicate budget renewal")
        usage = row.get("harness_usage", {})
        rounds.append(
            dict(
                id=request_id,
                revision=task["revision"] + 1,
                calls=task["calls"],
                requests=usage.get("requests", 0),
                tools=usage.get("tools", 0),
            )
        )

    async def _control(self, a, id, action, answers=None, *, renewal=None, expected_revision=None):
        check_payload(a, answers)
        await self.guard(a, action, task_id=id)
        if renewal is not None:
            await self.guard(a, "renew_budget", task_id=id, request_id=renewal, revision=expected_revision)

        def change(s):
            r = s["tasks"][id]
            t = r["task"]
            if action == "remove":
                return self._remove_task(s, id, t, a.owner)
            if answers and all(t["answers"].get(k) == v for k, v in answers.items()):
                return Task.model_validate(t)
            exhausted = (
                action == "resume"
                and renewal is not None
                and t["status"] == "failed"
                and t["reason"] == "step budget"
            )
            if t["status"] in terminal and not exhausted:
                raise Conflict("terminal")
            if action in {"answer", "resume"} and r.get("origin_goal"):
                goal = s.get("goals", {}).get(r["origin_goal"])
                if not goal or goal["status"] != "active":
                    raise Conflict("goal suspended")
                if r.get("automatic"):
                    from ..portfolio import authorized

                    now = self.clock()
                    if now >= t["deadline"] or not authorized(s, a.owner, r, now):
                        raise Conflict("goal authorization changed")
            if (r.get("held") or r.get("awaiting")) and action in {"resume", "answer"}:
                raise Conflict("routine paused")
            if action == "answer":
                self._answer_task(r, answers)
            if action == "resume":
                if expected_revision is not None and t["revision"] != expected_revision:
                    raise Stale("task changed")
                if t["status"] not in ("paused", "blocked") and not exhausted:
                    raise Conflict("not paused")
                if r["version"] != self.version:
                    raise Conflict("configuration changed")
                if renewal is not None:
                    self._renew_budget(r, renewal)
                r["retries"] = 0
            status = {"cancel": "cancelled", "pause": "paused", "revoke": "cancelled"}.get(
                action, "waiting" if t["questions"] else "queued"
            )
            self._transition(s, r, status)
            return Task.model_validate(t)

        return await self._db(a, change)

    async def answer(self, a, id, answers):
        return await self._control(a, id, "answer", answers)

    async def pause(self, a, id):
        return await self._control(a, id, "pause")

    async def resume(self, a, id, *, renewal_id: str | None = None, expected_revision: int | None = None):
        """Resume normally, or start a new hosted budget with a separately authorized command."""
        renewal = None
        if renewal_id is not None:
            if not renewal_id or expected_revision is None:
                raise ValueError("a budget renewal requires a command and task revision")
            renewal = digest(a.owner, id, renewal_id)
        return await self._control(a, id, "resume", renewal=renewal, expected_revision=expected_revision)

    async def cancel(self, a, id):
        return await self._control(a, id, "cancel")

    async def revoke(self, a, id):
        return await self._control(a, id, "revoke")

    async def remove(self, a, id):
        result = await self._control(a, id, "remove")
        from .advanced import delete_checkpoints

        await delete_checkpoints(self.storage, a.owner, id)
        return result

    async def run_chat(self, a: AccessContext, request_id: str, objective: str, *, context=None) -> Task:
        """Start a fresh foreground chat without enqueueing or claiming a scheduled job."""
        from ..core.lease import Lease
        from .inline import InlineChatStore
        from .models import AgentRun

        if not isinstance(self.storage, InlineChatStore) or self.harness is None:
            raise Conflict("inline chat requires a dedicated store and hosted Harness")
        row = await self.prepare(
            a, request_id, objective, notify="none", run=AgentRun(origin="chat"), context=context
        )
        await self.guard(a, "claim", task_id=request_id)
        lease = Lease(self.clock, self.lease)
        self._transition({}, row, "running")
        lease.claim(row)
        self.storage.start(a.owner, row)
        return await self._run_claimed(a, row, lease)

    def _claim_ready(self, s, r, lease):
        t = r["task"]
        if r["version"] != self.version:
            self._transition(s, r, "blocked", "configuration changed")
            return r
        if budget_used(r, "calls") >= (self.request_limit if self.harness else 128) and not r["pending"]:
            self._transition(s, r, "failed", "step budget")
            return r
        if t["delegated"] and (
            not t["calls"] or r["retries"] or t["status"] == "running" or r.pop("restart", False)
        ):
            r["starts"] += 1
            if r["starts"] > 16:
                self._transition(s, r, "failed", "start budget")
                return r
        self._transition(s, r, "running")
        lease.claim(r)
        return r

    async def tick(self, a: AccessContext, task_id: str | None = None) -> Task | None:
        await self.guard(a, "claim", task_id=task_id)
        from ..core.lease import Lease

        lease = Lease(self.clock, self.lease)

        def claim(s):
            now = self.clock()
            for r in sorted(s.get("tasks", {}).values(), key=lambda x: x["task"]["due"]):
                t = r["task"]
                if task_id is not None and t["id"] != task_id:
                    continue
                if t["status"] in terminal:
                    continue
                if t["deadline"] is not None and t["deadline"] <= now:
                    self._transition(s, r, "expired")
                    return r
                if t["status"] != "queued" and not (t["status"] == "running" and r["until"] <= now):
                    continue
                if t["due"] > now:
                    continue
                if r.get("automatic"):
                    from ..portfolio import authorized

                    if not authorized(s, a.owner, r, now):
                        self._transition(s, r, "cancelled", "goal authorization changed")
                        return r
                    # Custom step callbacks do not participate in the Harness request meter.
                    if self.model is None and self.harness is None:
                        continue
                    if (
                        r["automatic"].get("resources")
                        or r["automatic"].get("skill_id")
                        or r["automatic"].get("cooperate")
                    ) and self.harness is None:
                        # Only a host that can enforce each resource binding may run a scoped candidate.
                        continue
                    if any(
                        other is not r
                        and other.get("automatic")
                        and other["task"]["status"] == "running"
                        and other["until"] > now
                        for other in s["tasks"].values()
                    ):
                        continue
                return self._claim_ready(s, r, lease)
            return None

        row = await self._db(a, claim, item=task_id, fields=("action_results", "mds"))
        if not row:
            return None
        return await self._run_claimed(a, row, lease)

    async def _check_claim(self, a, row, task, active):
        if task.run:
            from ..runtime.runs import validate_run

            state = await self._db(a)
            active(state)
            validate_run(state, a.owner, task.run, self.clock())
            if task.run.caller:
                parent = state.get("tasks", {}).get(task.run.caller, {})
                if (
                    task.id not in parent.get("awaiting", {})
                    or parent["task"]["status"] != "paused"
                    or parent.get("held")
                ):
                    raise Denied("caller withdrawn")
                from .models import AgentRun as ParentRun

                validate_run(state, a.owner, ParentRun.model_validate(parent["task"]["run"]), self.clock())
        if self.context_guard and (row["context"] is not None):
            await self.context_guard(a, task, row["context"])
        await self.guard(
            a,
            "execute_grant" if task.delegated else "execute",
            task_id=task.id,
            signature=row["signature"],
            until=task.deadline,
        )

    def _fail_claim(self, s, r, transient, reason):
        if transient and r["retries"] < 3:
            r["task"]["due"] = self.clock() + (5, 30, 120)[r["retries"]]
            r["retries"] += 1
            self._transition(s, r, "queued", reason)
        else:
            self._transition(s, r, "blocked", reason)
        return Task.model_validate(r["task"])

    async def _run_claimed(self, a, row, lease):
        task = Task.model_validate(row["task"])
        if row["lease"] != lease.token:
            return task

        def active(s):
            current = lease.active(s["tasks"][task.id], task.id, task.deadline)
            if row.get("automatic"):
                from ..portfolio import authorized

                if not authorized(s, a.owner, current, self.clock()):
                    raise Stale("goal authorization changed")
            return current

        async def check():
            await self._check_claim(a, row, task, active)

        async def renew():
            await check()
            await self._db(a, lambda s: lease.claim(active(s)))

        async def step():
            await check()
            async with asyncio.timeout(self.timeout):
                if self.model is not None or self.harness is not None:
                    from .harness import HarnessTurn

                    return await HarnessTurn(self, a, row, active, check).run()
                return await self._step(a, row, active, check)

        try:
            return await lease.run(step, renew)
        except Stale:
            raise
        except Exception as exc:
            transient = isinstance(exc, (TimeoutError, ConnectionError))
            reason = type(exc).__name__

            def fail(s):
                return self._fail_claim(s, active(s), transient, reason)

            return await self._db(a, fail)

    async def _next_step(self, a, row, active, check, payload):
        """A persisted step can be resumed without charging or replanning it."""
        if row["pending"]:
            return step_adapter.validate_python(row["pending"])

        def count(s):
            active(s)["task"]["calls"] += 1

        await self._db(a, count)
        task = row["task"]
        task["calls"] += 1
        if not self.executor:
            raw = await invoke(self.planner, payload)
        elif not task["steps"]:
            raw = {"kind": "plan", "steps": [task["objective"]]}
        elif not task["notes"]:
            raw = {"kind": "advance", "note": await invoke(self.executor, payload)}
        else:
            raw = {"kind": "finish", "result": task["notes"][0]}
        step = step_adapter.validate_python(raw)
        check_payload(a, step.model_dump())
        await check()
        await self._db(a, lambda s: active(s).update(pending=step.model_dump()))
        return step

    @staticmethod
    def _set_questions(task, questions):
        ids = {q.id for q in questions}
        if (
            len(ids) != len(questions)
            or ids.intersection(task["answers"])
            or len(task["answers"]) + len(ids) > 16
        ):
            raise Conflict("questions")
        task["questions"] = [q.model_dump() for q in questions]

    async def _delegate_jobs(self, a, row, active, check, key, jobs):
        task = row["task"]

        async def run_job(job):
            ref = digest(key, job.member)
            await self.guard(a, "delegate", task_id=task["id"], member=job.member)
            old = row["assignments"].get(ref)
            if old and old["status"] == "completed":
                return old
            info = dict(key=ref, **job.model_dump(), status="running")
            await self._db(a, lambda s: active(s)["assignments"].update({ref: info}))
            history = [h for h in task["history"] if h.get("member") == job.member]
            try:
                summary = await invoke(self.members[job.member], deepcopy({**info, "history": history}))
            except Exception:
                await self._db(
                    a, lambda s: active(s)["assignments"].update({ref: {**info, "status": "failed"}})
                )
                raise
            if not isinstance(summary, str) or not summary.strip():
                raise ValueError("member result")
            await self.guard(a, "delegate", task_id=task["id"], member=job.member)
            await check()
            check_payload(a, summary)
            info.update(status="completed", summary=summary)
            await self._db(a, lambda s: active(s)["assignments"].update({ref: info}))
            return info

        tasks = [asyncio.create_task(run_job(job)) for job in jobs]
        await asyncio.gather(*tasks, return_exceptions=True)
        task["history"].extend(worker.result() for worker in tasks)

    async def _expand_task(self, a, row, active, check, step):
        task = row["task"]
        key = digest(a.owner, task["id"], task["calls"], step.model_dump())
        if task["delegated"] or len(task["notes"]) >= len(task["steps"]):
            raise Denied("cannot expand task")
        if len(task["history"]) + (len(step.jobs) if step.kind == "delegate" else 1) > 16:
            raise Conflict("collaboration limit")
        if step.kind == "read":
            if self.mode != "suggest":
                raise Denied("observe only")
            report = await self.report(
                a,
                key,
                task["id"],
                decision={"decision": "run", "action": step.model_dump(), "reason": step.reason},
            )
            if report["state"] != "completed":
                raise Unconfirmed(key)
            task["history"].append({"tool": step.tool, **report["receipt"]})
        else:
            if not isinstance(step, Delegate):
                raise Conflict("delegate")
            if len({j.member for j in step.jobs}) != len(step.jobs):
                raise Conflict("duplicate member")
            await self._delegate_jobs(a, row, active, check, key, step.jobs)

    async def _step(self, a, row, active, check):
        task = row["task"]
        payload = deepcopy(
            {
                **task,
                "context": row["context"],
                "tools": list(self.tools) if self.mode == "suggest" and not task["delegated"] else [],
                "members": [] if task["delegated"] else list(self.members),
            }
        )
        step = await self._next_step(a, row, active, check, payload)
        status, reason = "queued", ""
        if step.kind == "plan" and not task["steps"]:
            task["steps"] = step.steps
        elif step.kind == "advance" and len(task["notes"]) < len(task["steps"]):
            task["notes"].append(step.note)
        elif step.kind == "ask":
            self._set_questions(task, step.questions)
            status = "waiting"
        elif step.kind in ("delegate", "read"):
            await self._expand_task(a, row, active, check, step)
        elif step.kind == "blocked":
            status, reason = "blocked", step.reason
        elif step.kind == "finish":
            if not task["steps"] or len(task["steps"]) != len(task["notes"]):
                status, reason = "blocked", "unfinished checklist"
            elif await invoke(self.verifier, {**payload, "result": step.result}) is not True:
                status, reason = "blocked", "verification failed"
            else:
                await self.guard(a, "candidate", task_id=task["id"])
                status = "completed"
                task["result"] = step.result
        else:
            status, reason = "blocked", "inconsistent plan"
        await check()

        def commit(s):
            r = active(s)
            r.update(task=task, pending=None, retries=0, restart=status == "waiting")
            self._transition(s, r, status, reason)
            return Task.model_validate(r["task"])

        return await self._db(a, commit)

    async def drain(self, a: AccessContext, task_id: str | None = None, limit: int = 128) -> Task | None:
        last = None
        for _ in range(limit):
            row = await self.tick(a, task_id)
            if not row:
                break
            last = row
            if task_id is not None and row.status != "queued":
                break
        return last

    def start(self, a, interval=15):
        async def cycle():
            await self.drain(a)
            await self.pulse(a)
            if self.inbox:
                await self.flush(a)

        return self.poll(cycle, interval)
