"""QQ ingress and public group state. Nothing in the model can mint a group identity."""

import re
from contextvars import ContextVar
from pathlib import Path

from hyperbot import AccessContext, GroupAgent, GroupMessage, Identity, SQLiteStore

from utils.agents.harness_workspace import HarnessWorkspace
from utils.agents.runtime import run_bounded, run_serialized
from utils.configs import EnvConfig

from .private_learning import authored_text, sensitive
from .qq_conversation import decision_model

DIRECTORY = Path("cache/hyperbot/groups")
CONTROL = re.compile(r"^/群助手(?:\s+([\s\S]*))?$")
WORK = re.compile(r"^(执行|规划|后台)\s+([\s\S]+)$")
PUBLIC = frozenset(
    {
        "group.read",
        "group.memory",
        "group.route",
        "group.participate",
        "group.control",
        "group.task",
        "group.deliver",
        "submit",
        "grant",
        "claim",
        "execute",
        "execute_grant",
        "delegate",
        "inspect",
        "read",
        "answer",
        "resume",
        "pause",
        "cancel",
        "audit",
        "candidate",
        "evidence",
        "deliver",
    }
)
ingress: ContextVar[GroupChannel | None] = ContextVar("group_ingress", default=None)
_live = {}


def identity(bot, group, actor):
    return AccessContext(identity=Identity(realm_id=f"qq:{bot}", actor_id=str(actor)), scope_id=f"group:{group}")


async def withdraw(bot, group, **kwargs):
    actor = identity(bot, group, bot)

    def authorize(access, action, details) -> bool:
        return access == actor and action == "group.lifecycle"

    async with SQLiteStore(DIRECTORY) as store:
        agent = GroupAgent(storage=store, authorize=authorize)
        await agent.withdraw(actor, **kwargs)
        if kwargs.get("disband"):
            await HarnessWorkspace.clear_group_memory(DIRECTORY, actor.scope)


class GroupAccount:
    def __init__(self, bot, group, user, role=None):
        self.access = identity(bot, group, user)
        self.manager = role in {"owner", "admin"}
        self.store = SQLiteStore(DIRECTORY)
        self.agent = GroupAgent(storage=self.store, authorize=self.authorize)

    def memory_store(self):
        return HarnessWorkspace.group_memory_store(DIRECTORY, self.access.scope)

    async def run_topic(self, topic, operation):
        room = self.access.scope
        pool = f"qq-topics:{room}"
        if not topic:
            # Room-wide changes must not race an older permission snapshot.
            return await run_serialized(pool, operation)

        async def admitted():
            return await run_bounded(pool, operation, limit=EnvConfig.GROUP_TOPIC_CONCURRENCY)

        # A backlog on one topic must never occupy the other topics' slots.
        return await run_serialized(f"qq-topic:{room}:{topic}", admitted)

    async def authorize(self, access, action, details) -> bool:
        if access != self.access:
            return False
        if action == "group.manage":
            return self.manager
        if action in {"execute", "execute_grant", "delegate"}:
            state = await self.agent.state(access)
            return any(
                t.task_id == details.get("task_id")
                and t.task_owner == access.identity.actor_id
                and t.state == "open"
                and t.active
                for t in state.topics
            )
        return action in PUBLIC


class GroupChannel(GroupAccount):
    def __init__(self, event, group, user, seq, reply, role):
        super().__init__(event.self_id, group, user, role)
        self.event = event
        self.seq = str(seq)
        self.reply = str(reply) if reply else None
        self.segments = getattr(getattr(event, "data", None), "segments", [])
        command = CONTROL.fullmatch(authored_text(event))
        self.command = (command[1] or "").strip() if command else None
        self.work = WORK.fullmatch(self.command or "")
        self.decision = self.message = None
        self.updates = []
        self.call_text = ""
        self.consumed = False
        self.active = None

    async def route(self, text, *, addressed, proactive=True, opportunity=None):
        if not addressed and self.command is None:
            from .reply_context import segments_directly_mention_user

            addressed = segments_directly_mention_user(self.segments, self.event.self_id)
            if not addressed and (not proactive or any(p.get("type") == "mention" for p in self.segments)):
                return False
        self.message = GroupMessage(
            id=self.seq,
            text=text[:32768],
            reply_to=self.reply,
            addressed=addressed or self.command is not None,
            proactive=proactive,
            task=self.work is not None,
        )
        self.decision = await self.agent.route(
            self.access,
            self.message,
            opportunity=opportunity,
            topic_model=decision_model if addressed and self.command is None else None,
        )
        if self.decision.reason == "accepted":
            # Only the sender's own text quoting the actual invitation counts.
            raw = "".join(p.get("data", {}).get("text", "") for p in self.segments if p.get("type") == "text")
            if raw.strip() != text.strip() or any(
                p.get("type") not in {"text", "reply", "mention"} for p in self.segments
            ):
                self.decision = self.decision.model_copy(update={"action": "silent", "reason": "untrusted"})
        return self.command is not None or self.decision.action != "silent"

    @property
    def key(self):
        if self.decision is None:
            raise RuntimeError("group message not routed")
        return self.access.scope, self.decision.topic_id

    async def run_queued(self, operation):
        _, topic = self.key
        if self.command is not None and not self.work:
            # A resume/answer command has its own message ID but runs the
            # original task. Resolve it before taking any execution slot.
            parts = self.command.split(maxsplit=2)
            if len(parts) >= 2 and parts[0] in {"继续", "回答", "查看", "暂停", "取消"}:
                state = await self.agent.state(self.access)
                topic = next((t.id for t in state.topics if t.task_id == parts[1]), None)
            elif len(parts) >= 2 and parts[0] in {"静音", "恢复", "结束"}:
                topic = parts[1]
            else:
                topic = None

        return await self.run_topic(topic, operation)

    def start(self, admission):
        self.active = admission
        _live[self.key] = self

    async def close(self):
        if self.decision and _live.get(self.key) is self:
            del _live[self.key]
        await self.store.close()

    async def interrupt(self):
        """Stop only a live, identified topic before waiting behind its topic lock."""
        if not self.command:
            return
        op, _, key = self.command.partition(" ")
        if op not in {"暂停", "取消", "静音", "结束"} or not key:
            return
        for topic in (await self.agent.state(self.access)).topics:
            if op in {"暂停", "取消"}:
                matches = topic.task_id == key and topic.task_owner == self.access.identity.actor_id
            else:
                matches = topic.id == key and (topic.owner == self.access.identity.actor_id or self.manager)
            active = _live.get((self.access.scope, topic.id))
            if matches and active and active.active and topic.active:
                active.active.cancel()
                return

    def forward(self, context):
        """Do not bypass the queue. A late addition is processed as a separate turn."""
        if not self.decision or self.command is not None or self.decision.action != "supplement":
            return
        active = _live.get(self.key)
        if not active or any(p.get("type") not in {"text", "reply", "mention"} for p in self.segments):
            return
        if context.text.strip() and not sensitive(context.text) and len(active.updates) < 12:
            active.updates.append((self, context))

    def drain(self):
        items = []
        for channel, context in self.updates:
            if context.admission and context.admission.cancelled:
                continue
            if self.active:
                self.active.sources |= {channel.seq}
            items.append({"actor": channel.access.identity.actor_id, "id": channel.seq, "text": context.text[:1200]})
            channel.consumed = True
        self.updates.clear()
        return items
