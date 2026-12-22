"""Channel policy and public context around the existing Atlas task engine."""

from typing import Literal

from pydantic_ai_harness import ArtifactScanner

from ..atlas import Atlas
from ..atlas.models import terminal
from ..core import AccessContext, Component, Conflict, Denied, check_payload, digest, invoke
from ..sessions import SessionKey
from .capability import GroupContext
from .models import (
    Contribution,
    GroupDecision,
    GroupMemory,
    GroupMessage,
    GroupProfile,
    GroupState,
    MemoryKind,
    Topic,
)
from .participation import decide, related

__all__ = [
    "PUBLIC_SCANNER",
    "GroupAgent",
    "GroupProfile",
    "GroupMemory",
    "GroupDecision",
    "GroupMessage",
    "GroupState",
    "Topic",
]

PUBLIC_SCANNER = ArtifactScanner(
    extra_patterns={
        "credential": r"sk-[\w-]{16,}|(?:password|api[_-]?key|token|密码|验证码|密钥)\s*[:=： ]|Bearer\s+\S+",
    }
)


def _check(a, value):
    check_payload(a, value)
    if PUBLIC_SCANNER.scan(value).flagged:
        raise Denied("unsafe public data")


def _find(data, topic_id):
    for t in data.get("topics", []):
        if t["id"] == topic_id:
            return t
    raise Conflict("unknown topic")


def _open_topic(topics, scope, message_id, topic_id, actor, now):
    if topic_id != digest(scope, message_id)[:12]:
        raise Conflict("invalid topic id")
    if not any(t["id"] == topic_id for t in topics):
        if len(topics) >= 32:
            disposable = [t for t in topics if not Topic.model_validate(t).active]
            if not disposable:
                raise Conflict("too many open tasks")
            topics.remove(min(disposable, key=lambda t: t["updated"]))
        topics.append(Topic(id=topic_id, owner=actor, updated=now).model_dump())


class GroupAgent(Component):
    """Use a realm per installation, a scope per channel, and a distinct identity per speaker.

    The host authenticates membership, manager privileges and lifecycle events in authorize.
    Tasks are additionally partitioned by owner. Group observations never confer a grant.
    """

    async def session(
        self, a: AccessContext, topic_id: str, *, current=None, updates=None, extra=None
    ) -> GroupContext:
        """Load the authorized public topic and its per-run capability from one snapshot."""
        state = await self.state(a)
        if state.topic(topic_id).state != "open":
            raise Denied("inactive topic")
        return GroupContext(
            state,
            topic_id,
            current=current,
            updates=updates,
            extra=extra,
            session_key=SessionKey.topic(a, topic_id),
        )

    async def state(self, a: AccessContext) -> GroupState:
        await self.guard(a, "group.read")
        return GroupState.model_validate(await self.storage.apply("groups", a.scope))

    async def configure(self, a: AccessContext, profile: GroupProfile):
        await self.guard(a, "group.manage")
        _check(a, profile.persona + "\n" + profile.rules)
        await self.storage.apply(
            "groups", a.scope, lambda s: s.update(profile=profile.model_dump(), unattended=0, ignored=0)
        )

    async def remember(self, a: AccessContext, kind: MemoryKind, key: str, value: str, *, source: str):
        await self.guard(a, "group.memory" if kind == "member" else "group.manage")
        entry = GroupMemory(
            kind=kind,
            key=key,
            value=value.strip(),
            author=a.identity.actor_id,
            source=source,
            updated=self.clock(),
        )
        if kind == "member" and entry.key != entry.author:
            raise Denied("self disclosure only")
        _check(a, entry.key + " " + entry.value)

        def write(s):
            rows = [m for m in s.get("memory", []) if (m["kind"], m["key"]) != (kind, entry.key)]
            if len(rows) >= 64:
                raise Conflict("group memory full")
            s["memory"] = [*rows, entry.model_dump()]

        await self.storage.apply("groups", a.scope, write)
        return entry

    async def forget(self, a: AccessContext, kind: MemoryKind, key: str):
        await self.guard(
            a, "group.memory" if kind == "member" and key == a.identity.actor_id else "group.manage"
        )

        def remove(s):
            rows = s.get("memory", [])
            s["memory"] = [m for m in rows if (m["kind"], m["key"]) != (kind, key)]
            return len(s["memory"]) != len(rows)

        return await self.storage.apply("groups", a.scope, remove)

    async def route(
        self, a: AccessContext, message: GroupMessage, *, opportunity=None, topic_model=None
    ) -> GroupDecision:
        """Invoke the host's optional cheap/LLM gate only for undecided unsolicited messages."""
        await self.guard(a, "group.route")

        def choose(s):
            if message.addressed:
                s.update(unattended=0, ignored=0)
            elif message.proactive:
                s["unattended"] = min(10000, s.get("unattended", 0) + 1)
            state = GroupState.model_validate(s)
            decision = decide(a, state, message, self.clock())
            if decision.matched and decision.action != "silent":
                s.update(unattended=0, ignored=0)
            return state, decision

        state, decision = await self.storage.apply("groups", a.scope, choose)
        if (
            message.addressed
            and not decision.matched
            and decision.action == "answer"
            and topic_model
            and not PUBLIC_SCANNER.scan(message.text).flagged
        ):
            linked = await related(topic_model, message, state, self.clock())
            if linked:
                return GroupDecision(action="answer", topic_id=linked, matched=True, reason="continuation")
        if decision.reason == "candidate" and opportunity and await invoke(opportunity) is True:
            return decide(a, state, message, self.clock(), True)
        return decision

    async def begin(self, a: AccessContext, message: GroupMessage, decision: GroupDecision) -> Topic:
        await self.guard(a, "group.participate")
        if decision.action == "silent":
            raise Denied("silent")
        check_payload(a, message.model_dump())
        actor = a.identity.actor_id
        entry = Contribution(
            id=message.id,
            actor=actor,
            text=message.text[:800] if not PUBLIC_SCANNER.scan(message.text).flagged else "",
        )
        now = self.clock()

        def add(s):
            topics = s.setdefault("topics", [])
            if not decision.matched:
                _open_topic(topics, a.scope, message.id, decision.topic_id, actor, now)
            topic = _find(s, decision.topic_id)
            if topic["state"] != "open":
                raise Conflict("inactive topic")
            rows = topic["entries"]
            if decision.reason == "accepted":
                # Two users may have routed against the same offer before the first turn ran.
                if not topic["offered"] or not rows or message.reply_to not in rows[-1]["replies"]:
                    raise Conflict("invitation expired")
                topic["offered"] = False
            if not any(r["id"] == entry.id for r in rows):
                rows.append(entry.model_dump())
                topic["entries"] = [rows[0], *rows[-11:]] if len(rows) > 12 else rows
                topic["updated"] = now
            return Topic.model_validate(topic)

        return await self.storage.apply("groups", a.scope, add)

    async def delivered(
        self,
        a: AccessContext,
        topic_id: str,
        source: str,
        *,
        text: str,
        references=(),
        proactive=False,
        offered=False,
    ):
        """Only call with the actual public delivery receipt."""
        await self.guard(a, "group.deliver")
        check_payload(a, text)

        def save(s):
            topic = _find(s, topic_id)
            entry = next(
                (r for r in topic["entries"] if r["id"] == source and r["actor"] == a.identity.actor_id), None
            )
            if not entry or topic["state"] != "open":
                raise Conflict("expired contribution")
            entry.update(
                answer=text[:1000] if not PUBLIC_SCANNER.scan(text).flagged else "",
                replies=list(dict.fromkeys([*entry["replies"], *(str(v) for v in references)]))[-16:],
            )
            topic.update(offered=offered, updated=self.clock())
            if proactive:
                s["ignored"] = min(2, s.get("ignored", 0) + 1)

        await self.storage.apply("groups", a.scope, save)

    async def control(self, a: AccessContext, topic_id: str, state: Literal["open", "muted", "closed"]):
        topic = (await self.state(a)).topic(topic_id)
        await self.guard(a, "group.control" if topic.owner == a.identity.actor_id else "group.manage")
        if state not in ("open", "muted", "closed"):
            raise ValueError("invalid state")

        def change(s):
            row = _find(s, topic_id)
            if row["owner"] != topic.owner:
                raise Conflict("owner changed")
            row.update(state=state, updated=self.clock())
            if state == "closed":
                row.update(status="cancelled" if topic.active else topic.status, offered=False)

        await self.storage.apply("groups", a.scope, change)

    async def withdraw(
        self, a: AccessContext, *, message_id: str | None = None, actor: str | None = None, disband=False
    ):
        """Forget recalled sources, including derived answers and pending work."""
        await self.guard(a, "group.lifecycle")
        if sum([disband, message_id is not None, actor is not None]) != 1:
            raise ValueError("one withdrawal target required")

        def remove(s):
            prior = s.get("topics", [])
            if disband:
                s.clear()
                return prior
            s["memory"] = [
                m for m in s.get("memory", []) if m["source"] != message_id and m["author"] != actor
            ]
            s["topics"] = [
                t
                for t in s.get("topics", [])
                if not any(
                    e["actor"] == actor or e["id"] == message_id or message_id in e["replies"]
                    for e in t["entries"]
                )
            ]

            return [t for t in prior if t not in s["topics"]]

        removed = await self.storage.apply("groups", a.scope, remove)
        for topic in removed:
            if topic["task_id"]:
                await self._retire(a, topic["task_owner"], topic["task_id"])

    async def _retire(self, a, actor, key):
        # Only the lifecycle guard above may revoke data on behalf of an absent member.
        owner = a.model_copy(
            update={"identity": a.identity.model_copy(update={"actor_id": actor}), "credential": None}
        )

        async def allowed(current, action, details):
            return (
                current == owner
                and action in {"inspect", "cancel", "remove"}
                and details.get("task_id") == key
            )

        async with Atlas(storage=self.storage, authorize=allowed, clock=self.clock) as tasks:
            try:
                task = await tasks.get(owner, key)
                if task.status not in terminal:
                    await tasks.cancel(owner, key)
                await tasks.remove(owner, key)
            except KeyError:
                pass

    def runtime(self, **kwargs) -> Atlas:
        """Bind the native task engine to this store, authorization and clock."""
        return Atlas(storage=self.storage, authorize=self.authorize, clock=self.clock, **kwargs)

    async def submit(
        self,
        a: AccessContext,
        engine: Atlas,
        topic_id: str,
        source: str,
        objective: str,
        *,
        background=False,
        plan_first=False,
    ):
        await self.guard(a, "group.task", topic=topic_id, background=background)
        _check(a, objective)
        key = digest(a.owner, topic_id, source)[:16]

        def bind(s):
            t = _find(s, topic_id)
            topic = Topic.model_validate(t)
            if topic.state != "open" or (topic.active and topic.task_id != key):
                raise Conflict("occupied topic")
            if not any(e.actor == a.identity.actor_id and e.id == source for e in topic.entries):
                raise Denied("task requester mismatch")
            t.update(
                task_id=key,
                task_owner=a.identity.actor_id,
                status="queued",
                offered=False,
                background=background,
            )

        await self.storage.apply("groups", a.scope, bind)
        try:
            return await engine.submit(
                a,
                key,
                objective,
                context={"topic": topic_id, "source": source, "plan_first": plan_first},
                delegated=background,
                deadline=self.clock() + 86400 if background else None,
                notify="none",
            )
        except Exception:
            await self.status(a, topic_id, key, "failed")
            raise

    async def status(self, a: AccessContext, topic_id: str, task_id: str, status: str):
        await self.guard(a, "group.task", topic=topic_id)

        def update(s):
            t = _find(s, topic_id)
            if t["task_id"] != task_id or t["task_owner"] != a.identity.actor_id or t["state"] == "closed":
                raise Denied("not current task")
            t.update(status=status, updated=self.clock())

        await self.storage.apply("groups", a.scope, update)
