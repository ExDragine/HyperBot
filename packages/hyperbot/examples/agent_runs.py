"""Offline demonstration of a two-role run with a human checkpoint."""

import asyncio

from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel

from hyperbot import AccessContext, Atlas, Identity, ProjectTeam, Role, SQLiteStore, Stage, Workflow


async def main():
    owner = AccessContext(identity=Identity(realm_id="demo", actor_id="alice"), scope_id="reports")

    def authorize(access, action, details):
        # In production, map these actions to authenticated owners and restricted worker grants.
        return access == owner

    async def respond(messages, info):
        value = "Total 42" if "Compute" in str(messages) else "42"
        return ModelResponse(parts=[TextPart(value)])

    def verify(packet):
        return len(packet["stages"]) == 2 and packet["result"].endswith("42")

    async with SQLiteStore() as store:
        team = ProjectTeam(storage=store, authorize=authorize)
        await team.assign(owner, "numbers", Role(name="writer", brief="Calculate"))
        await team.assign(owner, "numbers", Role(name="editor", brief="Check"))
        agent = Atlas(storage=store, authorize=authorize, model=FunctionModel(respond), verifier=verify)
        runs = agent.runs
        draft = await runs.draft(
            owner,
            Workflow(
                name="totals",
                project="numbers",
                stages=[
                    Stage(instruction="Compute the sum", member="writer"),
                    Stage(instruction="Review and report", member="editor", approval=True),
                ],
                acceptance="Total must equal 42",
            ),
        )
        await runs.decide(owner, draft["id"], draft["version"], True)
        await runs.schedule(owner, "job", "Sum 40 and 2", origin="workflow", workflow=draft["id"])
        paused = await agent.tick(owner, "job")
        assert paused.status == "waiting"
        # Simulate the authenticated owner's explicit response to the printed question.
        print(paused.questions[0].question)
        await agent.answer(owner, "job", {paused.questions[0].id: "批准"})
        await agent.tick(owner, "job")
        print(await runs.result(owner, "job"))


if __name__ == "__main__":
    asyncio.run(main())
