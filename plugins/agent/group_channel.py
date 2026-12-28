"""Basic QQ group participation and withdrawal for the lifetime of an incoming event."""

from contextvars import ContextVar

from utils.agents.group_turn import clear_group_memory
from utils.agents.runtime import run_serialized

ingress: ContextVar[GroupChannel | None] = ContextVar("group_ingress", default=None)
_live: set[GroupChannel] = set()


async def withdraw(bot, group, *, message_id=None, actor=None, disband=False):
    """Revoke matching ingress even when a notice races the reply gate or the queue."""
    for channel in tuple(_live):
        if channel.room != (str(bot), str(group)):
            continue
        if disband or channel.actor == actor or (message_id and message_id in channel.sources):
            channel.withdrawn = True
            if channel.admission:
                channel.admission.cancel()
    if disband:
        await clear_group_memory(bot, group)


class GroupChannel:
    def __init__(self, event, group, user, seq, reply):
        self.event = event
        self.room = str(event.self_id), str(group)
        self.actor = str(user)
        self.seq = str(seq)
        self.sources = {self.seq}
        if reply:
            self.sources.add(str(reply))
        self.segments = getattr(event.data, "segments", [])
        self.call_text = ""
        self.wake_prefix = ""
        self.addressed = False
        self.decision = self.admission = None
        self.withdrawn = False
        _live.add(self)

    async def route(self, *, addressed, proactive=True, opportunity=None):
        from .reply_context import segments_directly_mention_user

        if self.event is None:
            return False
        self.addressed = addressed or segments_directly_mention_user(self.segments, self.event.self_id)
        if not self.addressed and (not proactive or any(p.get("type") == "mention" for p in self.segments)):
            return False
        self.decision = self.addressed or bool(opportunity and await opportunity())
        return self.decision and not self.withdrawn

    def detach_event(self):
        """Once routed, only the channel identity and withdrawal state are needed."""
        self.event = None
        self.segments = []

    def attach(self, admission):
        self.admission = admission
        if admission:
            admission.sources |= self.sources
            if self.withdrawn:
                admission.cancel()

    async def run_queued(self, operation):
        async def admitted():
            if not self.withdrawn:
                return await operation()
            return False

        bot, group = self.room
        return await run_serialized(f"qq-group:{bot}:{group}", admitted)

    async def close(self):
        _live.discard(self)
        self.admission = None
