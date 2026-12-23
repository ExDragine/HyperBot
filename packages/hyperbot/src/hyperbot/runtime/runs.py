"""Persistent run metadata shares the task transaction, including event admission and settlement."""

from __future__ import annotations

from typing import Literal
from uuid import uuid4

from pydantic import Field, model_validator

from ..atlas.coordinator import TaskComponent
from ..atlas.models import AgentRun, Scope, Task, terminal
from ..atlas.routines import _append_notice, _valid
from ..core import Conflict, Denied, Key, Model, Stale, Text, canonical, check_payload, digest, invoke


class Stage(Model):
    instruction: Text = Field(max_length=800)
    member: str = Field(default="", max_length=80)
    when_contains: str = Field(default="", max_length=100)
    approval: bool = False


class Workflow(Model):
    scopes: list[Scope] = Field(default_factory=list, max_length=12)
    name: Key
    project: str = Field(default="", max_length=80)
    mode: Literal["procedure", "workflow"] = "workflow"
    stages: list[Stage] = Field(min_length=1, max_length=8)
    acceptance: Text = Field(max_length=500)
    sources: list[Key] = Field(default_factory=list, max_length=4)

    @model_validator(mode="after")
    def valid(self):
        if any(s.member and not self.project for s in self.stages) or self.stages[0].when_contains:
            raise ValueError("workflow needs a project for roles and an unconditional first stage")
        if len(set(self.sources)) != len(self.sources):
            raise ValueError("duplicate workflow source")
        if self.mode == "procedure" and (
            self.project
            or self.sources
            or self.scopes
            or any(s.approval or s.when_contains for s in self.stages)
        ):
            raise ValueError("inline procedures must be unconditional and tool-free")
        return self


def profile(state, project, name):
    if not name:
        return {}
    item = state.get("projects", {}).get(project, {}).get("bots", {}).get(name)
    if not item or not item["enabled"]:
        raise Denied("inactive Bot")
    return item


def bind(s, project, bot, workflow):
    parts = []
    if bot:
        parts.append(profile(s, project, bot)["id"])
    if workflow:
        item = s.get("workflows", {}).get(workflow)
        if not item or not item["active"]:
            raise Denied("workflow not approved")
        parts.append(item["version"])
        spec = item["spec"]
        parts.extend(
            profile(s, spec["project"], stage["member"])["id"] for stage in spec["stages"] if stage["member"]
        )
        for key in spec["sources"]:
            grant = s.get("operations", {}).get(key, {})
            if grant.get("status") != "active" or grant["operation"]["kind"] != "page":
                raise Denied("page not authorized")
            parts.append(grant["signature"])
    if workflow and item.get("binding") and item["binding"] != digest(parts[int(bool(bot)) :]):
        raise Denied("workflow role changed")
    return digest(parts) if parts else ""


def validate_run(state, owner, run, now):
    if not run:
        return
    if run.routine:
        r = state.get("routines", {}).get(run.routine)
        if not _valid(owner, r, now) or r.get("binding", "") != run.binding:
            raise Denied("routine suspended")
    if bind(state, run.project, run.bot, run.workflow) != run.binding:
        raise Denied("capability binding changed")
    if run.workflow:
        for key in state["workflows"][run.workflow]["spec"]["sources"]:
            if state["operations"][key]["expires"] <= now:
                raise Denied("source expired")


def expire_links(s, key, action, now):
    from ..goal_events import observe_task

    for item in s.get("tasks", {}).values():
        task = item["task"]
        if (task.get("run") or {}).get("routine") != key or task["status"] in terminal:
            continue
        if action == "pause" and task["status"] in {"running", "queued", "waiting"}:
            item["held"] = True
            status = "paused"
        elif action == "resume" and item.pop("held", False):
            status = "paused" if item.get("awaiting") else "waiting" if task["questions"] else "queued"
        elif action == "delete":
            status = "cancelled"
        else:
            continue
        item["lease"] = None
        previous = task["status"]
        task.update(status=status, revision=task["revision"] + 1)
        observe_task(s, task, previous, now)


def settle(s, owner, row, now):
    """Atomically archive a verified output, update the recipient mailbox and enqueue delivery."""
    t = row["task"]
    run = AgentRun.model_validate(t["run"])
    validate_run(s, owner, run, now)
    key = t["id"]
    history = s.setdefault("artifacts", [])
    ref = digest(owner, key, t["result"])
    history.append(
        dict(
            id=key,
            hash=ref,
            at=now,
            project=run.project,
            bot=run.bot,
            workflow=run.workflow,
            routine=run.routine,
            source=run.source,
            event=run.event,
            parent=run.parent,
            title=t["objective"][:180],
            usage=row.get("harness_usage", {}),
            steps=row.get("stages", []),
            inputs=[
                dict(source=y["source"], hash=digest(y["text"]))
                for h in t.get("history", [])
                for y in h.get("materials", {}).get("sources", [])
            ],
            evidence_hash=digest(run.evidence) if run.evidence else "",
            feedback="",
        )
    )
    del history[:-128]
    if run.bot:
        member = profile(s, run.project, run.bot)
        member["episodes"] = [
            *member["episodes"][-15:],
            dict(id=key, goal=t["objective"][:160], result=t["result"][:800]),
        ]
    if run.workflow:
        spec = s["workflows"][run.workflow]["spec"]
        for step in row.get("stages", []):
            if step["member"] and step["result"]:
                member = profile(s, spec["project"], step["member"])
                member["episodes"] = [
                    *member["episodes"][-15:],
                    dict(id=key, goal=step["step"][:160], result=step["result"][:800]),
                ]
    if run.routine:
        rule = s["routines"][run.routine]
        body = t["result"]
        if run.summary and run.summary not in body:
            body = run.summary + "\n" + body
        if run.source:
            body += f"\n{run.source} · {run.quote}"
        _append_notice(
            s,
            owner,
            dict(
                id=uuid4().hex,
                task=run.routine,
                run_id=key,
                status="routine",
                revision=rule["version"],
                body=body,
                due=now,
                read=False,
                sent=False,
            ),
        )


class RunEngine(TaskComponent):
    """Owner-bound entry points for queueing and running named, recoverable work."""

    def __init__(self, agent):
        super().__init__(storage=agent.storage, authorize=agent.authorize, clock=agent.clock)
        self.agent = agent

    async def workflows(self, a):
        await self.guard(a, "run_read")
        return (await self._db(a)).get("workflows", {})

    async def procedures(self, a, objective):
        """Expose only relevant accepted instructions, without implicitly granting any actions."""
        flows = await self.workflows(a)
        return [
            dict(
                id=k,
                name=row["spec"]["name"],
                instructions=[stage["instruction"] for stage in row["spec"]["stages"]],
                acceptance=row["spec"]["acceptance"],
            )
            for k, row in flows.items()
            if row["active"]
            and row["spec"]["mode"] == "procedure"
            and row["spec"]["name"].casefold() in objective.casefold()
        ][:2]

    async def draft(self, a, spec: Workflow, *, example=""):
        await self.guard(a, "workflow_propose")
        data = Workflow.model_validate(spec).model_dump()
        check_payload(a, data)
        key = uuid4().hex[:16]

        def save(s):
            items = s.setdefault("workflows", {})
            if len(items) >= 32:
                raise Conflict("workflow limit")
            if example and not any(x["id"] == example for x in s.get("artifacts", [])):
                raise Conflict("unknown demonstration")
            row = dict(
                id=key, spec=data, example=example, active=False, version=digest(a.owner, key, data, example)
            )
            items[key] = row
            return row

        return await self._db(a, save)

    async def decide(self, a, key, version, accept):
        await self.guard(a, "workflow_manage", id=key, version=version, accept=accept)

        def change(s):
            row = s["workflows"][key]
            if row["version"] != version:
                raise Stale("workflow")
            if not accept:
                del s["workflows"][key]
                return
            row["active"] = True
            row["binding"] = bind(s, "", "", key)

        await self._db(a, change)

    async def schedule(
        self,
        a,
        key,
        goal,
        *,
        project="",
        bot="",
        workflow="",
        parent="",
        origin="handoff",
        due=None,
        scopes=(),
        economy=False,
    ):
        state = await self._db(a)
        if bot and not scopes:
            member = profile(state, project, bot)
            scopes = member.get("scopes", [])
            economy = member.get("economy", False)
        if workflow:
            scopes = state["workflows"][workflow]["spec"].get("scopes", [])
        await self.guard(
            a,
            "run_schedule",
            task_id=key,
            project=project,
            bot=bot,
            workflow=workflow,
            origin=origin,
            scopes=list(scopes),
        )
        if parent and not any(x["id"] == parent for x in state.get("artifacts", [])):
            raise Conflict("handoff needs a verified result")
        binding = bind(state, project, bot, workflow)
        if not bot and not workflow and origin not in ("initiative", "background"):
            raise Conflict("missing destination")
        if bool(bot) != bool(project) or (bot and workflow):
            raise Conflict("project and bot required together")
        run = AgentRun(
            scopes=list(scopes),
            economy=economy,
            origin=origin,
            project=project,
            bot=bot,
            workflow=workflow,
            binding=binding,
            parent=parent,
        )
        if origin == "initiative":
            offer = state["initiative"]["offers"][key]
            run = run.model_copy(update={"evidence": offer.get("materials", "")})
        old = state.get("tasks", {}).get(key)
        start = old["task"]["due"] if old else (due or self.clock())
        record = await self.agent.prepare(
            a, key, goal, run=run, due=start, delegated=True, deadline=start + 86400, notify="all"
        )

        def save(s):
            validate_run(s, a.owner, run, self.clock())
            if origin == "initiative":
                offers = s.get("initiative", {}).get("offers", {})
                offer = offers.get(key)
                if (
                    not offer
                    or offer["until"] <= self.clock()
                    or (offer["goal"], offer["parent"]) != (goal, parent)
                ):
                    raise Denied("no current offer")
                del offers[key]
            return self.agent.enqueue(s, record)

        return await self._db(a, save)

    async def prepare_routine(self, a, row, spec, source, result):
        key = digest(a.owner, row["id"], row["runs"])[:16]
        scopes = spec.scopes
        if spec.bot and not scopes:
            scopes = profile(await self._db(a), spec.project, spec.bot).get("scopes", [])
        if spec.workflow:
            scopes = (await self._db(a))["workflows"][spec.workflow]["spec"].get("scopes", [])
        run = AgentRun(
            origin="routine",
            scopes=scopes,
            routine=row["id"],
            project=spec.project,
            bot=spec.bot,
            workflow=spec.workflow,
            binding=row.get("binding", ""),
            source=spec.source,
            event=row["events"][0]["id"] if spec.kind == "event" else "",
            evidence=source,
            previous=row.get("snapshot", ""),
            summary=result.summary,
            quote=result.quote,
        )
        await self.guard(
            a, "run_dispatch", routine=row["id"], signature=row["signature"], task_id=key, scopes=scopes
        )
        return await self.agent.prepare(
            a,
            key,
            spec.goal,
            run=run,
            deadline=min(row["until"], self.clock() + 86400),
            delegated=True,
            notify="attention",
        )

    async def artifacts(self, a, query=""):
        await self.guard(a, "run_read")
        s = await self._db(a)
        return [
            x
            for x in reversed(s.get("artifacts", []))
            if query.casefold()
            in (x["id"] + " " + x["title"] + " " + x["project"] + " " + x["bot"]).casefold()
        ]

    async def mailbox(self, a, project, bot):
        await self.guard(a, "run_read")
        state = await self._db(a)
        member = profile(state, project, bot)
        return [
            Task.model_validate(x["task"])
            for x in state.get("tasks", {}).values()
            if (x["task"].get("run") or {}).get("binding") == digest([member["id"]])
        ]

    async def feedback(self, a, key, note):
        await self.guard(a, "workflow_manage", id=key, feedback=True)
        check_payload(a, note)
        if len(note) > 500:
            raise ValueError("feedback limit")

        def change(s):
            for x in s.get("artifacts", []):
                if x["id"] == key:
                    if x.get("feedback") == note:
                        return
                    x["feedback"] = note
                    from ..goals import artifact_feedback_changed

                    artifact_feedback_changed(s, key, self.clock())
                    return
            raise Conflict("unknown report")

        await self._db(a, change)

    async def result(self, a, key):
        await self.guard(a, "run_read")
        s = await self._db(a)
        item = next((x for x in s.get("artifacts", []) if x["id"] == key), None)
        if not item:
            raise Conflict("unknown artifact")
        value = s["tasks"][key]["task"]["result"]
        if digest(a.owner, key, value) != item["hash"]:
            raise Stale("artifact changed")
        return value

    async def context(self, a, task: Task):
        await self.guard(a, "run_read")
        s = await self._db(a)
        run = task.run
        if not run:
            return {}
        validate_run(s, a.owner, run, self.clock())
        prior = []
        for x in reversed(s.get("artifacts", [])):
            if x["id"] == run.parent or (run.routine and x["routine"] == run.routine):
                prior.append(
                    dict(
                        id=x["id"],
                        at=x["at"],
                        text=s["tasks"][x["id"]]["task"]["result"][:2000],
                        feedback=x.get("feedback", ""),
                    )
                )
                if len(prior) >= 2:
                    break
        return dict(
            bot=profile(s, run.project, run.bot),
            previous_results=prior,
            source=run.source,
            event=run.event,
            text=run.evidence,
            previous=run.previous,
            summary=run.summary,
        )

    async def materials(self, turn, *, sensitive=None):
        """Freeze one audited set of authorized inputs across suspension and recovery."""
        await turn.check()
        await self.guard(turn.a, "run_read")
        for h in turn.task.history:
            if "materials" in h:
                return h["materials"]
        context = await self.context(turn.a, turn.task)
        run = turn.task.run
        if run and run.workflow:
            state = await self._db(turn.a)
            context["sources"] = []
            for key in state["workflows"][run.workflow]["spec"]["sources"]:
                await turn.check()
                grant = state["operations"][key]
                url = grant["operation"]["payload"]
                text = grant["snapshot"]
                if self.agent.source_reader and self.clock() - grant["last"] >= 60:
                    await self.guard(
                        turn.a, "run_source", task_id=turn.task.id, id=key, signature=grant["signature"]
                    )
                    text = await invoke(self.agent.source_reader, url)
                await turn.check()
                if not isinstance(text, str) or not text.strip() or len(text) > 12000:
                    raise Denied("invalid source")
                context["sources"].append(dict(source=url, text=text[:4000]))
        if sensitive and sensitive(canonical(context)):
            raise Denied("sensitive materials")
        await turn.record({"materials": context})
        return context

    async def stages(self, turn, execute):
        """Resume from the last committed step. The host supplies a bounded, read-only Harness run per step."""
        a, task = turn.a, turn.task
        run = task.run
        state = await self._db(a)
        validate_run(state, a.owner, run, self.clock())
        workflow = Workflow.model_validate(state["workflows"][run.workflow]["spec"])
        results = turn.row.get("stages", [])[:]
        for index, stage in enumerate(workflow.stages):
            if index < len(results):
                continue
            await turn.check()
            source = results[-1]["result"] if results else ""
            value = ""
            if not stage.when_contains or stage.when_contains.casefold() in source.casefold():
                question = f"step_{index}"
                if stage.approval and task.answers.get(question) != "批准":
                    turn.questions = [
                        {
                            "id": question,
                            "question": stage.instruction[:500] + "\n批准执行此步骤？",
                            "options": ["批准", "拒绝"],
                        }
                    ]
                    return None
                role = profile(state, workflow.project, stage.member)
                value = await invoke(execute, stage, role, results, workflow.acceptance)
                if turn.suspended:
                    return None
                if not isinstance(value, str) or not value.strip() or len(value) > 8192:
                    raise Denied("invalid stage output")
                check_payload(a, value)
            results.append(dict(member=stage.member, step=stage.instruction, result=value))
            await turn.check()

            def save(s, results=results):
                row = turn.active(s)
                validate_run(s, a.owner, run, self.clock())
                row.update(stages=results, plan=[])
                row["task"].update(steps=[], notes=[])

            await self._db(a, save)
        return next(x["result"] for x in reversed(results) if x["result"])

    async def accept_offer(self, a, key):
        await self.guard(a, "run_read")
        offer = (await self._db(a))["initiative"]["offers"][key]
        return await self.schedule(a, key, offer["goal"], parent=offer["parent"], origin="initiative")

    async def focus(self, a, goal, *, sources=None):
        """Consent to evaluate a specific goal against new, verified work. Empty clears it."""
        await self.guard(a, "routine_manage")
        goal = goal.strip()
        if len(goal) > 300:
            raise ValueError("focus length")
        check_payload(a, goal)

        def change(s):
            if goal and not s.get("attention", {}).get("suggestions"):
                raise Denied("initiative disabled")
            s.pop("initiative", None)
            if goal:
                s["initiative"] = dict(goal=goal, offers={}, next=0, token=uuid4().hex, sources=sources or {})

        await self._db(a, change)

    @staticmethod
    def _initiative_snapshot(s, now):
        focus = s.get("initiative", {})
        if (
            not focus
            or not s.get("attention", {}).get("suggestions")
            or focus["next"] > now
            or now - s.get("suggested", -86400) < 86400
        ):
            return None
        reports = [
            dict(id=r["id"], goal=r["title"], summary=s["tasks"][r["id"]]["task"]["result"][:700])
            for r in s.get("artifacts", [])[-5:]
        ]
        pending = [
            r["task"]["objective"][:160]
            for r in s.get("tasks", {}).values()
            if r["task"]["status"] not in terminal
        ][-10:]
        payload = dict(goal=focus["goal"], reports=reports, pending=pending)
        fingerprint = digest(payload)
        if not focus.get("sources") and (not reports or focus.get("seen") == fingerprint):
            return None
        return payload, fingerprint, focus["token"]

    @staticmethod
    async def _initiative_body(a, packet, result, key, verify, render):
        if not result.goal:
            return ""
        if (result.parent or not packet.get("observations")) and result.parent not in {
            r["id"] for r in packet["reports"]
        }:
            raise Denied("unknown report")
        if await invoke(verify, {**packet, "result": result.model_dump()}) is not True:
            raise Denied("initiative review")
        body = await invoke(render, key, result)
        if not isinstance(body, str) or not body.strip() or len(body) > 1000:
            raise Denied("initiative message")
        check_payload(a, body)
        return body

    @staticmethod
    def _can_suggest(s, offers, goal, now):
        for k, v in list(offers.items()):
            if v["until"] <= now:
                del offers[k]
        if any(x["goal"] == goal for x in offers.values()):
            return False
        return now - s.get("suggested", -86400) >= 86400

    async def initiative(self, a, *, analyze, verify, render, observe=None):
        """At most one evaluation per six hours, and only for changed inputs."""
        await self.guard(a, "initiative_check")
        now = self.clock()

        state = await self._db(a)
        request = self._initiative_snapshot(state, now)
        if not request:
            return None
        packet, signature, token = request

        def claim(s):
            if self._initiative_snapshot(s, now) != request:
                raise Stale("initiative changed")
            s["initiative"]["next"] = now + 21600

        await self._db(a, claim)
        if sources := state["initiative"].get("sources"):
            extra = await invoke(observe, sources, state["initiative"].get("recent", []))
            check_payload(a, extra)
            packet["observations"] = extra
            signature = digest(packet)
            current = (await self._db(a)).get("initiative", {})
            if current.get("token") != token or current.get("seen") == signature:
                return None
        result = NextAction.model_validate(await invoke(analyze, packet))
        check_payload(a, result.model_dump())
        key = uuid4().hex[:16]
        body = await self._initiative_body(a, packet, result, key, verify, render)
        await self.guard(a, "initiative_check")

        def save(s):
            focus = s.get("initiative", {})
            if focus.get("token") != token or focus["next"] != now + 21600:
                raise Stale("focus changed")
            focus["seen"] = signature
            if not body:
                return None
            offers = focus["offers"]
            if not self._can_suggest(s, offers, result.goal, now):
                return None
            s["suggested"] = now
            offers[key] = dict(
                goal=result.goal,
                parent=result.parent,
                until=now + 86400,
                materials=canonical(packet.get("observations", {}))[:7000],
            )
            _append_notice(
                s,
                a.owner,
                dict(
                    id=uuid4().hex,
                    task=key,
                    status="suggestion",
                    revision=1,
                    body=body,
                    due=now,
                    read=False,
                    sent=False,
                ),
            )
            return key

        return await self._db(a, save)


class NextAction(Model):
    goal: str = Field(default="", max_length=300)
    parent: str = Field(default="", max_length=64)
    reason: str = Field(default="", max_length=250)
