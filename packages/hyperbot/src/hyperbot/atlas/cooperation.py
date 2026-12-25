"""Read-only project cooperation. Atlas jobs are the single source of truth."""

from __future__ import annotations

import asyncio
from uuid import uuid4

from pydantic import Field
from pydantic_ai.exceptions import ModelTimeoutError

from ..core import Conflict, Model, Stale, Text, check_payload, invoke
from ..core.lease import Lease
from .team import Discussion

CALLS = 10
SECONDS = 45


class Finding(Model):
    evidence: Text = Field(max_length=800)
    followup: str = Field(max_length=200)
    preferred: str = Field(default="", max_length=160)


class Verdict(Model):
    approved: bool
    report: Text = Field(max_length=1000)


class Paused(Conflict):
    """Needs operator attention or a later retry."""


def _job(text, member="", source=""):
    return dict(text=text, member=member, source=source, attempts=0, until=0)


def _start(team, topic):
    names = sorted(n for n in team["roles"] if team.get("bots", {}).get(n, {}).get("enabled", True))
    if len(names) < 2:
        raise Conflict("need workers and reviewer")
    reviewer = next((n for n in names if n in {"复核", "审核", "审查"}), names[-1])
    workers = [n for n in names if n != reviewer]
    jobs = [_job(team["roles"][n], n) for n in workers]
    return dict(
        id=uuid4().hex,
        version=team["version"],
        topic=topic,
        workers=workers,
        reviewer=reviewer,
        jobs=jobs,
        calls=0,
        reviews=0,
    )


def _schedule(run, now):
    jobs = run["jobs"]
    pending = [(i, j) for i, j in enumerate(jobs) if "result" not in j]
    if run["reviews"] >= 3:
        raise Paused("review limit")
    if not pending and run.get("mutual") and not any(j.get("peer") for j in jobs):
        # Both independent findings are durable before either peer sees the other.
        for member, peer in zip(run["workers"], reversed(run["workers"]), strict=True):
            check = _job(f"对照原始材料逐项检查{peer}的独立报告，列出复算依据、差异和核验结论。", member)
            check["peer"] = peer
            pending.append((len(jobs), check))
            jobs.append(check)
    if not pending:
        jobs.append(_job("独立核对所有要求和证据，给出完整最终答复或具体返工项", run["reviewer"]))
        pending = [(len(jobs) - 1, jobs[-1])]
    busy = {j["owner"] for _, j in pending if j["until"] > now}
    for i, j in pending:
        if j["until"] > now:
            continue
        fixed = j["member"] and (not j["attempts"] or j["member"] == run["reviewer"] or run.get("mutual"))
        candidates = [j["member"]] if fixed else run["workers"]
        available = [n for n in candidates if n not in busy]
        if available:

            def score(n, j=j):
                return (
                    n == j.get("owner"),
                    n == j["source"],
                    n != j.get("preferred"),
                    sum(x.get("owner") == n for x in jobs),
                )

            yield i, min(available, key=score)


async def _packet(team, run, index, now):
    evidence, lines, active = [], [], {}
    for i, job in enumerate(run["jobs"], 1):
        if "result" in job:
            evidence.append(dict(id=i, author=job["owner"], task=job["text"], evidence=job["result"]))
            kind = "FAIL" if job["owner"] == run["reviewer"] else "OBSERVED"
            lines.append(f"{kind} #{i} {job['owner']} {job['result'][:90]}")
        elif job["until"] > now:
            active[str(i)] = job["owner"]
    job = run["jobs"][index]
    name = job["owner"]
    topic = run["topic"]
    # Keep initial parallel work independent even when a retry sees completed jobs.
    if isinstance(topic, dict) and len(run["workers"]) > 1 and index < len(run["workers"]):
        topic = {k: v for k, v in topic.items() if k != "draft"}
        evidence, lines = [], []
    return dict(
        topic=topic,
        name=name,
        role=team["roles"][name],
        check_conflicts=index == 0 and len(run["workers"]) > 1,
        peers={n: team["roles"][n] for n in run["workers"] if n != name},
        task=job["text"],
        board="\n".join(lines),
        evidence=evidence,
        active=active,
    )


def _save(run, index, answer):
    jobs = run["jobs"]
    job = jobs[index]
    if isinstance(answer, Verdict):
        run["reviews"] += 1
        job["result"] = answer.report
        if answer.approved:
            run["final"] = answer.report
        else:
            jobs.append(_job(answer.report, source=job["owner"]))
    else:
        job["result"] = answer.evidence
        extra = answer.followup.strip()
        if extra and not any(j["text"].casefold() == extra.casefold() for j in jobs):
            proposed = _job(extra, source=job["owner"])
            if answer.preferred in run["workers"]:
                proposed["preferred"] = answer.preferred
            jobs.append(proposed)
    job.update(until=0, lease=None)


class TeamLoop:
    """One scheduler for project and goal teams. The host supplies the fenced transaction."""

    seconds = SECONDS
    duration = 150

    async def _change(self, fn, member=None):
        raise NotImplementedError

    async def _drive(self, key, respond):
        async with asyncio.timeout(self.duration):
            while True:
                lease = Lease(self.team.clock, self.seconds)

                def claim(team, run, lease=lease):
                    if not run or run["id"] != key:
                        raise Stale("replaced")
                    if "final" in run:
                        return team, run, []
                    batch = []
                    for index, name in _schedule(run, self.team.clock()):
                        job = run["jobs"][index]
                        if run["calls"] >= CALLS or job["attempts"] >= 3:
                            raise Paused("budget")
                        run["calls"] += 1
                        job.update(owner=name, attempts=job["attempts"] + 1)
                        lease.claim(job)
                        batch.append(index)
                    if not batch:
                        raise Paused("busy")
                    return team, run, batch

                team, run, batch = await self._change(claim)
                if not batch:
                    return run
                tasks = [asyncio.create_task(self._work(team, run, i, lease, respond)) for i in batch]
                try:
                    await asyncio.gather(*tasks)
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)

    async def _work(self, team, run, index, lease, respond):
        name = run["jobs"][index]["owner"]
        schema = Verdict if name == run["reviewer"] else Finding

        def current(_, active):
            if not active or active["id"] != run["id"]:
                raise Stale("cancelled")
            lease.active(active["jobs"][index], run["id"])
            return active

        packet = await _packet(team, run, index, self.team.clock())
        check_payload(self.a, packet)
        await self._change(current, name)
        try:
            async with asyncio.timeout(self.seconds - 3):
                answer = schema.model_validate(await invoke(respond, packet, schema))
        except (TimeoutError, ModelTimeoutError):

            def release(t, r):
                job = current(t, r)["jobs"][index]
                job.update(until=0, lease=None, timed_out=True)

            await self._change(release, name)
            return
        check_payload(self.a, answer.model_dump())
        await self._change(lambda t, r: _save(current(t, r), index, answer), name)


class Cooperation(TeamLoop):
    def __init__(self, team, access, project):
        self.team, self.a, self.project = team, access, project

    async def cancel(self):
        await self.team.guard(self.a, "team_manage", project=self.project)

        def drop(state):
            team = state["projects"][self.project]
            if team.pop("cooperation", None):
                team["version"] = uuid4().hex
                return True
            return False

        return await self.team._db(self.a, drop)

    async def _change(self, fn, member=None):
        await self.team.guard(self.a, "team_read")
        await self.team.guard(self.a, "team_consult", project=self.project, member=member)

        def apply(state):
            team = state.get("projects", {}).get(self.project)
            if not team:
                raise Stale("project removed")
            run = team.get("cooperation")
            if run and team["version"] != run["version"]:
                run = None
            return fn(team, run)

        return await self.team._db(self.a, apply)

    async def run(self, topic, respond):
        """Pass None to resume unfinished work, including an undelivered verdict."""
        if topic is not None and (not topic.strip() or len(topic) > 1000):
            raise ValueError("topic")
        check_payload(self.a, topic)

        def begin(team, run):
            if topic is None:
                if not run:
                    raise Conflict("nothing to resume")
            elif run:
                raise Paused("pending")
            else:
                run = team["cooperation"] = _start(team, topic)
            return run["id"]

        key = await self._change(begin)
        run = await self._drive(key, respond)
        notes = {}
        for member in run["workers"]:
            own = [j["result"] for j in run["jobs"] if j["owner"] == member]
            notes[member] = "\n".join(own)[-1200:] or "原任务已由其他成员接管"
        notes[run["reviewer"]] = run["final"]
        discussion = Discussion(project=self.project, version=run["version"], topic=run["topic"], notes=notes)
        await self.team.validate(self.a, discussion)
        return discussion, run
