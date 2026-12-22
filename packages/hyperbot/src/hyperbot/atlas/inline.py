"""Single-turn storage for an inline chat. Only a suspended turn needs promotion."""

import json

from ..core import Conflict, Denied, canonical


class InlineChatStore:
    """One owner on one event loop. No SQL, polling, or shared task queue."""

    def __init__(self, owner: str):
        self.owner = owner
        self._snapshot = "{}"

    async def apply(self, name, key, fn=None):
        if name != "tasks" or key != self.owner:
            raise Denied("wrong inline chat partition")
        # As with SQLiteStore, mutators are synchronous. Publish only after success;
        # a caller retaining the returned object cannot mutate the next snapshot.
        state = json.loads(self._snapshot)
        if fn is None:
            return state
        result = fn(state)
        self._snapshot = canonical(state)
        return result

    def start(self, owner, row):
        if owner != self.owner or self._snapshot != "{}":
            raise Conflict("inline chat already bound")
        self._snapshot = canonical({"tasks": {row["task"]["id"]: row}})
