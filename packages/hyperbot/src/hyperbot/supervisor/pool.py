import asyncio
from collections import defaultdict
from contextlib import asynccontextmanager

from ..core import Conflict


class ReviewPool:
    def __init__(self, total=8, per_scope=2, max_queue=64):
        self.total = total
        self.per_scope = per_scope
        self.max_queue = max_queue
        self.active = defaultdict(int)
        self.queue = []
        self.condition = asyncio.Condition()

    @asynccontextmanager
    async def slot(self, scope, final):
        ticket = (scope, final, object())

        def ready():
            if sum(self.active.values()) >= self.total:
                return False
            for item in sorted(self.queue, key=lambda i: not i[1]):
                if self.active[item[0]] < self.per_scope:
                    return item is ticket
            return False

        async with self.condition:
            if len(self.queue) >= self.max_queue:
                raise Conflict("review queue full")
            self.queue.append(ticket)
            try:
                await self.condition.wait_for(ready)
                self.active[scope] += 1
            finally:
                self.queue.remove(ticket)
                self.condition.notify_all()
        try:
            yield
        finally:
            async with self.condition:
                self.active[scope] -= 1
                self.condition.notify_all()
