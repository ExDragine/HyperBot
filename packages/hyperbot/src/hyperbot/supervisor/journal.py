"""A single-loop append-only journal for embedding and replay."""

from copy import deepcopy

from ..core import Conflict


class MemoryJournal:
    def __init__(self):
        self._rows = []

    @property
    def seq(self) -> int:
        return len(self._rows)

    def append(self, event: str, **data) -> int:
        seq = self.seq
        self._rows.append(dict(seq=seq, type=event, data=deepcopy(data)))
        return seq

    async def read_events(self, start: int, end: int) -> list[dict]:
        if not 0 <= start <= end <= self.seq:
            raise Conflict("journal bounds")
        return deepcopy(self._rows[start:end])
