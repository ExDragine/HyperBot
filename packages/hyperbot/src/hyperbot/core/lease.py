"""Shared fencing and structured cancellation for the two durable queues."""

import asyncio
from uuid import uuid4

from . import Stale


class Lease:
    def __init__(self, clock, seconds, *, field="until"):
        self.token = uuid4().hex
        self.clock, self.seconds, self.field = clock, seconds, field

    def claim(self, row):
        row["lease"] = self.token
        row[self.field] = self.clock() + self.seconds

    def active(self, row, key, deadline=None):
        now = self.clock()
        if (
            row.get("lease") != self.token
            or row[self.field] <= now
            or (deadline is not None and now >= deadline)
        ):
            raise Stale(key)
        return row

    async def run(self, step, renew):
        async def heartbeat():
            while True:
                await asyncio.sleep(self.seconds / 3)
                await renew()

        work, pulse = asyncio.create_task(step()), asyncio.create_task(heartbeat())
        try:
            done, _ = await asyncio.wait((work, pulse), return_when=asyncio.FIRST_COMPLETED)
            if pulse in done:
                pulse.result()
            return work.result()
        finally:
            work.cancel()
            pulse.cancel()
            await asyncio.gather(work, pulse, return_exceptions=True)
