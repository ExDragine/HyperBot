"""Owner-controlled project teams. Notes are committed only after a host-confirmed turn."""

from __future__ import annotations

import asyncio
from uuid import uuid4

from pydantic import Field

from ..core import Conflict, Denied, Key, Model, Stale, Text, check_payload, invoke
from .coordinator import TaskComponent


class Role(Model):
    name: Key
    brief: Text = Field(max_length=500)


class Discussion(Model):
    project: Key
    version: Key
    topic: Text = Field(max_length=1000)
    notes: dict[Key, Text] = Field(min_length=1, max_length=4)


class ProjectTeam(TaskComponent):
    async def projects(self, a):
        await self.guard(a, "team_read")
        return (await self._db(a)).get("projects", {})

    async def assign(self, a, project, role: Role):
        role = Role.model_validate(role)
        if not isinstance(project, str) or not project.strip() or len(project) > 80:
            raise ValueError("project")
        check_payload(a, [project, role.model_dump()])
        await self.guard(a, "team_manage", project=project)

        def update(state):
            teams = state.setdefault("projects", {})
            if project not in teams and len(teams) >= 12:
                raise Conflict("project limit")
            team = teams.setdefault(project, dict(roles={}, history=[]))
            if len(team["roles"]) >= 4 and role.name not in team["roles"]:
                raise Conflict("team limit")
            bots = team.setdefault("bots", {})
            if role.name not in bots or team["roles"].get(role.name) != role.brief:
                bots[role.name] = dict(
                    id=uuid4().hex, name=role.name, brief=role.brief, enabled=True, core={}, episodes=[]
                )
            team["roles"][role.name] = role.brief
            team.pop("cooperation", None)
            team["version"] = uuid4().hex

        await self._db(a, update)

    async def remove(self, a, project, member=None):
        await self.guard(a, "team_manage", project=project)

        def update(state):
            teams = state["projects"]
            if member:
                del teams[project]["roles"][member]
                teams[project].get("bots", {}).pop(member, None)
                teams[project].pop("cooperation", None)
                teams[project]["version"] = uuid4().hex
            if not member or not teams[project]["roles"]:
                del teams[project]

        await self._db(a, update)

    @staticmethod
    def _update_memory(bot, memory):
        topic, value = memory
        if not topic or len(topic) > 40 or len(value) > 500:
            raise ValueError("memory")
        if value:
            bot["core"][topic] = value
        else:
            bot["core"].pop(topic, None)
        if len(bot["core"]) > 24:
            raise Conflict("memory limit")

    async def configure(self, a, project, name, *, enabled=None, memory=None, scopes=None, economy=None):
        await self.guard(a, "team_manage", project=project)
        check_payload(a, memory)

        def update(s):
            team = s["projects"][project]
            bot = team["bots"][name]
            if scopes is not None or economy is not None:
                from ..runtime.workspace import SCOPES

                if scopes is not None:
                    if not set(scopes) <= SCOPES:
                        raise ValueError("unknown bot scopes")
                    bot["scopes"] = sorted(set(scopes))
                if economy is not None:
                    bot["economy"] = bool(economy)
                bot["id"] = uuid4().hex
            if enabled is not None:
                bot["enabled"] = enabled is True
            if memory is not None:
                self._update_memory(bot, memory)
            team.pop("cooperation", None)
            team["version"] = uuid4().hex

        await self._db(a, update)

    async def validate(self, a, discussion: Discussion):
        await self.guard(a, "team_consult", project=discussion.project)
        team = (await self.projects(a)).get(discussion.project)
        if not team or team["version"] != discussion.version:
            raise Stale("team changed")

    async def consult(self, a, project, topic, *, respond):
        check_payload(a, topic)
        if not isinstance(topic, str) or not topic.strip() or len(topic) > 1000:
            raise ValueError("topic")
        await self.guard(a, "team_consult", project=project)
        team = (await self.projects(a))[project]
        notes = {}
        async with asyncio.timeout(60):
            for name, brief in sorted(team["roles"].items()):
                bot = team.get("bots", {}).get(name, {})
                if not bot.get("enabled", True):
                    continue
                await self.guard(a, "team_consult", project=project, member=name)
                current = (await self.projects(a)).get(project)
                if not current or current["version"] != team["version"]:
                    raise Stale("team changed")
                note = await invoke(
                    respond,
                    dict(
                        name=name,
                        brief=brief,
                        topic=topic,
                        memory=bot.get("core", {}),
                        episodes=bot.get("episodes", [])[-3:],
                        history=team["history"][-2:],
                        handoff=dict(notes),
                    ),
                )
                if not isinstance(note, str) or not note.strip() or len(note) > 1200:
                    raise Denied("invalid handoff")
                check_payload(a, note)
                notes[name] = note
        result = Discussion(project=project, version=team["version"], topic=topic, notes=notes)
        await self.validate(a, result)
        return result

    async def commit(self, a, discussion: Discussion, *, receipt):
        await self.validate(a, discussion)
        if not receipt.confirmed:
            raise Denied("missing receipt")
        await self.guard(a, "team_commit", project=discussion.project, receipt=receipt.key)
        check_payload(a, [discussion.model_dump(), receipt.key])

        def save(s):
            team = s.get("projects", {}).get(discussion.project)
            if not team:
                raise Stale("project removed")
            if any(r["turn"] == receipt.key for r in team["history"]):
                return
            if team["version"] != discussion.version or {
                n for n in team["roles"] if team.get("bots", {}).get(n, {}).get("enabled", True)
            } != set(discussion.notes):
                raise Stale("project changed")
            for name, note in discussion.notes.items():
                if bot := team.get("bots", {}).get(name):
                    bot["episodes"] = [
                        *bot["episodes"][-15:],
                        dict(id=receipt.key, goal=discussion.topic[:160], result=note[:800]),
                    ]
            entry = dict(turn=receipt.key, topic=discussion.topic, notes=discussion.notes)
            team.pop("cooperation", None)
            team.update(version=uuid4().hex, history=[*team["history"][-7:], entry])

        await self._db(a, save)

    def cooperation(self, a, project):
        from .cooperation import Cooperation

        return Cooperation(self, a, project)
