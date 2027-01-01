"""Membership, withdrawal and confirmed delivery boundaries for pending group questions."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from core.contracts.recovery import GroupSources


@dataclass
class GroupCheckpoint:
    sources: GroupSources
    authorize: Callable[[GroupSources], Awaitable[bool]]
    _save: Callable[[GroupSources], None] | None = None

    def bind_delivery(self, save: Callable[[GroupSources], None]) -> None:
        self._save = save

    def record_delivery(self, sequences: set[str]) -> None:
        """A withdrawn question must also invalidate the pending conversation."""
        if self._save is not None and sequences:
            sources = GroupSources(
                trigger_id=self.sources.trigger_id, sequences=self.sources.sequences | sequences,
            )
            self._save(sources)

    async def inherit(self, prior: GroupSources) -> bool:
        if not prior.sequences or not await self.authorize(prior):
            return False
        self.sources = GroupSources(
            trigger_id=min(prior.trigger_id, self.sources.trigger_id),
            sequences=prior.sequences | self.sources.sequences,
        )
        return True
