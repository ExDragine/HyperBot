"""Read-only teams nested in a single authorized Atlas goal task."""

from __future__ import annotations

from typing import Literal

from .atlas.cooperation import TeamLoop, _start
from .core import Denied, Model, check_payload, digest, invoke

# Only these identifiers cross goal boundaries. No generated instructions, names or arguments.
ROLES = {
    "证据核查": "逐项核对原始材料、遗漏、重复和冲突，注明出处。",
    "数据核算": "从原始数据独立计算，列出算式和差额。",
    "风险分析": "检查反例、边界条件和缺失信息。",
    "方案比较": "比较不同选择的依据、适用条件和取舍。",
    "成果编排": "逐项对照验收条件，组织可直接交付的内容。",
}


class SmallOrganization(Model):
    lead: Literal["证据核查", "风险分析"]
    review: Literal["独立重算", "反例检验", "逐项验收"]

    def roles(self):
        return {
            self.lead: ROLES[self.lead],
            "复核": f"{self.review}，只使用本次材料，检查验收要求并交付最终结果。",
        }


class Organization(SmallOrganization):
    specialist: Literal["数据核算", "方案比较", "成果编排"]

    def roles(self):
        return {**super().roles(), self.specialist: ROLES[self.specialist]}


def team_budget(analysts=1, reuse=True, mutual=False):
    """One independent review, plus planning unless the exact team can be reused."""
    return analysts * (2 if mutual else 1) + 1 + int(not reuse)


def _reclaim(_, run):
    for job in run["jobs"]:
        if "result" not in job:
            job.update(lease=None, until=0)


class GoalTeam(TeamLoop):
    # A background reviewer can take longer than a foreground QQ turn.
    seconds = 125
    duration = 420

    def __init__(self, turn):
        self.turn = turn
        self.team = turn.host
        self.a = turn.a

    async def _change(self, fn, member=None):
        await self.turn.check()

        def update(state):
            session = self.turn.active(state)["goal_team"]
            return fn(session, session["cooperation"])

        return await self.team._db(self.a, update)

    async def run(self, draft, respond):
        """Charge every inference to the parent task, including retries and independent review."""
        turn = self.turn
        await turn.check()
        state = await self.team._db(self.a)
        row = turn.active(state)
        ticket = row.get("automatic", {})
        if not ticket.get("cooperate") or row.get("effects") or not turn.task.delegated:
            raise Denied("team not granted")
        resources = ticket.get("resources") or {}
        if resources.get("write_files") or resources.get("post_apps"):
            raise Denied("read-only team")

        async def request(packet, schema):
            check_payload(self.a, packet)
            await turn.charge("requests", self.team.request_limit)
            output = schema.model_validate(await invoke(respond, packet, schema))
            await turn.check()
            check_payload(self.a, output.model_dump())
            return output

        session = row.get("goal_team")
        if session and "cooperation" in session:
            # The new parent lease fences every old member. Reclaim only unfinished work.
            await self._change(_reclaim)
        else:
            if session:
                draft = session["draft"]
            if not draft or turn.suspended:
                raise Denied("missing draft")
            check_payload(self.a, draft)
            if not session:
                await self.team._db(self.a, lambda s: turn.active(s).update(goal_team={"draft": draft}))
            packet = await turn.review_packet()
            brief = dict(objective=packet["objective"], criterion=packet["goal_criterion"])
            skill = state.get("goal_skills", {}).get(ticket.get("skill_id"), {})
            schema = SmallOrganization if ticket.get("analysts") == 1 else Organization
            learned = skill.get("organization") if ticket.get("reuse_team", True) else None
            plan = schema.model_validate(learned) if learned else await request(brief, schema)
            session = dict(
                version=turn.task.id, plan=plan.model_dump(), roles=plan.roles(), reused=bool(learned)
            )
            from .goal_skills import trace

            material = dict(
                parent_tasks=1,
                operations=trace(packet),
                write_count=len(row.get("effects", {})),
                **brief,
                draft=draft,
                answers=packet["answers"],
                evidence=[v for e in packet["history"] for v in e.get("evidence", [])],
            )
            if skill:
                material["method"] = skill["method"]
            check_payload(self.a, material)
            run = _start(session, material)
            if ticket.get("mutual"):
                run["mutual"] = True
                run["topic"]["mutual"] = True
            run["workers"].sort(key=lambda name: name != plan.lead)
            run["jobs"].sort(key=lambda job: run["workers"].index(job["member"]))
            session["cooperation"] = run
            await self.team._db(self.a, lambda s: turn.active(s).update(goal_team=session))

        result = await self._drive(session["cooperation"]["id"], request)
        audit = dict(
            reused=session["reused"],
            requests=result["calls"] + int(not session["reused"]),
            reviews=result["reviews"],
            assignments=[j["owner"] for j in result["jobs"]],
            as_planned=all(j["owner"] == j["member"] for j in result["jobs"] if j["member"]),
        )
        await self._change(lambda t, _: t.update(audit=audit, approved=digest(result["final"])))
        return result["final"]
