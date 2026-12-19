"""Continue an offline Pydantic AI conversation after reopening SQLite."""

import asyncio
from tempfile import TemporaryDirectory

from pydantic_ai import Agent, UsageLimits
from pydantic_ai.models.test import TestModel

from hyperbot import AccessContext, Atlas, Identity, SQLiteStore


async def main():
    access = AccessContext(identity=Identity(realm_id="demo", actor_id="alice"), scope_id="inbox")

    def authorize(caller, action, details):
        return (
            caller == access and action in {"session.read", "session.write"} and details["thread"] == "book"
        )

    agent = Agent(TestModel(call_tools=[], custom_output_text="Chapter three."))
    limits = UsageLimits(request_limit=1)
    with TemporaryDirectory() as path:
        async with SQLiteStore(path) as store:
            chat = Atlas(storage=store, authorize=authorize).session(access, "book")
            candidate = await chat.run(agent, "Where did we stop?", usage_limits=limits, commit=False)
            print(candidate.output)  # In a delivery-managed host, await confirmation before saving.
            await chat.save(candidate)

        async with SQLiteStore(path) as store:
            chat = Atlas(storage=store, authorize=authorize).session(access, "book")
            result = await chat.run(agent, "Repeat that.", usage_limits=limits)
            print(result.output, result.conversation.usage.requests, "requests in two turns")


if __name__ == "__main__":
    asyncio.run(main())
