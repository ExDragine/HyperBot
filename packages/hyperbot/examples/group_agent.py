"""Answer a group question directly, then opt into a separate collaborative task."""

import asyncio

from pydantic_ai import Agent
from pydantic_ai.models.test import TestModel

from hyperbot import AccessContext, GroupAgent, GroupMessage, GroupProfile, Identity


def member(name: str) -> AccessContext:
    return AccessContext(identity=Identity(realm_id="demo", actor_id=name), scope_id="team")


async def authorize(access, action, details):
    if access not in (member("alice"), member("bob")):
        return False
    if action in {"group.lifecycle", "group.manage"}:
        return access == member("alice")
    return action in {
        "group.route",
        "group.participate",
        "group.task",
        "group.read",
        "group.deliver",
        "submit",
        "claim",
        "execute",
        "candidate",
        "inspect",
    }


async def main():
    owner = member("alice")
    async with GroupAgent(authorize=authorize) as group:
        await group.configure(owner, GroupProfile(mode="mention_only", scopes=[]))
        await group.remember(owner, "decision", "launch", "Friday", source="p1")
        bob = member("bob")
        question = GroupMessage(id="q1", text="When is launch?", addressed=True)
        decision = await group.route(bob, question)
        if decision.action != "answer":
            raise RuntimeError("expected a direct answer")
        qa = await group.begin(bob, question, decision)
        context = await group.session(bob, qa.id, current=question)
        agent = Agent(TestModel(call_tools=[], custom_output_text="Friday."), capabilities=[context])
        answer = await agent.run(
            question.text, conversation=context.conversation, usage_limits=context.limits(4, 4)
        )
        print(answer.output)
        await group.delivered(bob, qa.id, question.id, text=answer.output, references=["q2"])

        # A separate, authenticated work command is the first point that needs Atlas.
        request = GroupMessage(id="p2", text="Draft the launch note", addressed=True, task=True)
        topic = await group.begin(owner, request, await group.route(owner, request))

        async def execute(turn):
            context = await group.session(owner, topic.id)
            result = await turn.run_agent(
                TestModel(call_tools=[], custom_output_text="Launch on Friday, including Linux."),
                turn.task.objective,
                instructions="Draft one public sentence.",
                capabilities=[context],
                conversation=context.conversation,
                limits=context.limits(4, 4),
                deps=None,
            )
            return result.output

        def verify(task):
            return task["result"] == "Launch on Friday, including Linux."

        async with group.runtime(harness=execute, verifier=verify) as runtime:
            task = await group.submit(owner, runtime, topic.id, request.id, request.text)
            extra = GroupMessage(id="p3", text="Include Linux", reply_to="p2")
            decision = await group.route(bob, extra)
            if decision.action != "supplement":
                raise RuntimeError("unexpected routing")
            await group.begin(bob, extra, decision)
            done = await runtime.tick(owner, task.id)
            if not done or done.status != "completed":
                raise RuntimeError("task failed")
            await group.status(owner, topic.id, task.id, done.status)
            print(done.result)
            # Replace the demo print with a confirmed delivery from your channel adapter.
            await group.delivered(owner, topic.id, request.id, text=done.result, references=["p4"])


if __name__ == "__main__":
    asyncio.run(main())
