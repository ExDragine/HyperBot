"""Only verified source identifiers may cross the group recovery boundary."""

from collections.abc import Callable
from typing import Protocol

from pydantic import BaseModel, PositiveInt


class GroupSources(BaseModel, frozen=True):
    """Earliest trigger and the QQ sequences used by all prior steps."""

    trigger_id: PositiveInt
    sequences: frozenset[str]


class CheckpointProvenance(Protocol):
    sources: GroupSources

    def bind_delivery(self, save: Callable[[GroupSources], None]) -> None: ...
    async def inherit(self, prior: GroupSources) -> bool: ...
