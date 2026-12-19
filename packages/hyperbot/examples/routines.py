"""Offline event, independent verification and owner inbox. No external actions."""

import asyncio

from hyperbot import AccessContext, Atlas, Bulletin, Identity, Routine, Routines, Signal, SQLiteStore


async def main():
    owner = AccessContext(identity=Identity(realm_id="demo", actor_id="alice"), scope_id="private")

    def allow(who, action, details):
        # In a service, bind "routine_manage" to a separate authenticated user request.
        return who == owner and action in {
            "routine_manage",
            "routine_read",
            "routine_propose",
            "routine_event",
            "routine_run",
            "inbox",
        }

    async def analyze(packet):
        return Bulletin(notify=True, summary="Build completed.", quote=packet["text"])

    async def review(packet):
        return packet["text"] == "Build 37 passed" and packet["result"]["summary"] == "Build completed."

    async with SQLiteStore() as store:
        jobs = Routines(storage=store, authorize=allow)
        agent = Atlas(storage=store, authorize=allow)
        draft = await jobs.propose(owner, Routine(kind="event", source="ci", goal="Summarize builds"))
        await jobs.manage(owner, draft["id"], "confirm", signature=draft["signature"])
        event = Signal(id="build-37", topic="ci", text="Build 37 passed")
        await jobs.publish(owner, event)
        await jobs.tick(owner, analyze=analyze, verify=review)
        (notice,) = await agent.messages(owner)
        print(notice["body"])


if __name__ == "__main__":
    asyncio.run(main())
