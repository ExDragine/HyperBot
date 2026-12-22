"""Run the real FastMCP tasks extension and Atlas on independent HTTP sessions."""

# ruff: noqa: S101
import asyncio
import json
import socket
import sys
import threading
import time
from pathlib import Path

import mcp_types as wire
import uvicorn
from fastmcp import Context, FastMCP
from fastmcp_tasks import TasksExtension
from hyperbot import AccessContext, AgentRun, Atlas, Identity, SQLiteStore
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel

assert Path.cwd() != Path(sys.argv[1]).resolve()
sys.path.insert(0, sys.argv[1])
from utils.agents import mcp_continuation as bridge  # noqa: E402
from utils.mcp import build_mcp_toolset  # noqa: E402

api = FastMCP("test")
api.add_extension(TasksExtension(url="memory://"))
writes = []
started = []
release = threading.Event()


def choose_city(ctx):
    if not ctx.input_responses:
        return wire.InputRequiredResult(
            input_requests={
                "opaque": wire.ElicitRequest(
                    params=wire.ElicitRequestFormParams(
                        message="Which city?",
                        requested_schema={
                            "type": "object",
                            "properties": {"value": {"type": "string"}},
                            "required": ["value"],
                        },
                    )
                )
            },
            request_state="private-state",
        )
    assert ctx.request_state == "private-state"
    answer = ctx.input_responses["opaque"]
    if answer.action != "accept":
        return "declined"
    writes.append(answer.content["value"])
    return "saved " + answer.content["value"]


@api.tool
async def choose(ctx: Context):
    return choose_city(ctx)


@api.tool
async def unsafe_form(ctx: Context):
    if ctx.input_responses:
        reply = ctx.input_responses["key"]
        assert reply.action == "decline" and not reply.content
        return "safely declined"
    return wire.InputRequiredResult(
        input_requests={
            "key": wire.ElicitRequest(
                params=wire.ElicitRequestFormParams(
                    message="Enter a password",
                    requested_schema={"type": "object", "properties": {"password": {"type": "string"}}},
                )
            )
        },
        request_state="blocked-state",
    )


@api.tool(task=True)
async def remote(ctx: Context) -> str:
    started.append("remote")
    while not release.is_set():
        await asyncio.sleep(0.02)
    return "remote result"


@api.tool(task=True)
async def remote_question(ctx: Context):
    return choose_city(ctx)


def call(name, **kwargs):
    return ModelResponse(parts=[ToolCallPart(name, kwargs)])


def done():
    return ModelResponse(parts=[TextPart("verified")])


access = AccessContext(identity=Identity(realm_id="qq:1", actor_id="1"), scope_id="private:1")


async def execute(key, model, *, start=False, reply=None, headers=None, background=False, blocked=False):
    async def harness(turn):
        try:
            entry = {"url": url, "headers": headers or {"x-test": "alpha"}}
            listed = await build_mcp_toolset(entry).list_tools()
            toolset = build_mcp_toolset(entry, tools=listed)
            tools, caps = [], []
            flow = bridge.attach_mcp(turn, [toolset], tools, caps)

            async def request(messages, info):
                return await model(messages, info, flow)

            result = await turn.run_agent(
                FunctionModel(request),
                "test",
                instructions="test",
                deps=None,
                tools=tools,
                capabilities=caps,
                toolsets=[toolset],
            )
            return result.output if result else None
        except Exception:
            if blocked:
                raise
            import traceback

            traceback.print_exc()
            raise

    async with SQLiteStore(Path("db")) as database:
        agent = Atlas(
            storage=database,
            harness=harness,
            authorize=lambda *_: True,
            verifier=lambda *_: True,
            clock=lambda: time.time() + (10 if background and not start else 0),
        )
        if start:
            await agent.submit(
                access,
                key,
                "choose",
                delegated=background,
                deadline=time.time() + 600,
                run=AgentRun(origin="background", scopes=["mcp"]) if background else None,
            )
        elif reply:
            await agent.answer(access, key, reply)
        elif not background:
            await agent.resume(access, key)
        outcome = await agent.tick(access, key)
        assert (outcome.status == "blocked") == blocked, outcome
        row = (await database.task_state(access.owner))["tasks"][key]
        if outcome.status == "completed":
            assert not row.get("mcp") and not row.get("deferred")
        elif not blocked:
            assert "mcp" in row
        assert "alpha" not in str(row.get("mcp"))
        return outcome


async def exercise_forms(name):
    step = 0

    async def model(messages, info, flow):
        nonlocal step
        step += 1
        text = str(messages)
        if step == 1:
            return call(name)
        if step == 2:
            assert "Which city?" in text, text[-700:]
            return call("ask_user", questions=[{"question": "Which city?", "id": "city"}])
        if step == 3:
            assert "Which city?" in text and "Suzhou" in text, text[-700:]
            return call("answer_mcp", request_id=flow.pending["request_id"], answers=[{"value": "Suzhou"}])
        assert "saved Suzhou" in text, text[-700:]
        return done()

    waiting = await execute(name, model, start=True)
    assert waiting.status == "waiting", waiting
    result = await execute(name, model, reply={"city": "Suzhou"})
    assert result.result == "verified", result


async def self_answer(*, decline=False):
    step = 0

    async def model(messages, info, flow):
        nonlocal step
        step += 1
        visible = {t.name for t in info.function_tools}
        if step == 1:
            assert "answer_mcp" not in visible
            return call("choose")
        if step == 2:
            assert "answer_mcp" in visible and "choose" not in visible
            assert "private-state" not in str(messages) and "opaque" not in str(messages)
            if decline:
                return call("answer_mcp", request_id=flow.pending["request_id"], action="decline")
            return call("answer_mcp", request_id=flow.pending["request_id"], answers=[{"value": 1}])
        if step == 3 and not decline:
            assert "requested JSON types" in str(messages)
            return call("answer_mcp", request_id=flow.pending["request_id"], answers=[{"value": "Guangzhou"}])
        assert ("declined" if decline else "saved Guangzhou") in str(messages)
        return done()

    result = await execute("decline" if decline else "self", model, start=True)
    assert result.result == "verified", result


async def exercise_qq_approvals():
    from test.integration.scripted_model import scripted_model
    from tools.mcp_client import native_mcp_toolsets
    from utils.agent_context import AgentContext
    from utils.agents.private_turn import PrivateRun, private_run
    from utils.agents.pydantic_runtime import run_pydantic
    from utils.agents.workspace import prepare_workspace

    root, memory = prepare_workspace("sandbox", "test")

    async def host(turn):
        data = PrivateRun("1", harness=turn, scopes=frozenset({"mcp"}))

        def model(messages, info):
            if not turn.task.answers:
                return call("choose")
            if len(turn.task.answers) == 1:
                assert "Which city?" in str(messages)
                return call("answer_mcp", request_id=turn.row["mcp"]["request_id"], answers=[{"value": "Beijing"}])
            assert "saved Beijing" in str(messages)
            return done()

        with private_run.set(data):
            try:
                result = await run_pydantic(
                    model=scripted_model([model]),
                    tools=[],
                    skill_tools=[],
                    system_prompt="test",
                    middleware=[],
                    state={"messages": [{"role": "user", "content": "choose Beijing"}]},
                    context=AgentContext("1", None, None, root),
                    config={},
                    document=None,
                    memory_dir=memory,
                    profile="qq",
                    allow_local_tools=True,
                    reporter=None,
                    mcp_loader=native_mcp_toolsets,
                )
            except Exception:
                import traceback

                traceback.print_exc()
                raise
        if turn.suspended:
            assert not data.observations, data.observations
            return None
        assert "saved Beijing" in str(data.observations), data.observations
        return result["messages"][-1].text

    async with SQLiteStore(Path("db")) as database:
        agent = Atlas(storage=database, harness=host, authorize=lambda *_: True, verifier=lambda *_: True)
        key = "approval"
        await agent.submit(
            access,
            key,
            "choose Beijing",
            delegated=True,
            deadline=time.time() + 300,
            run=AgentRun(origin="background", scopes=["mcp"]),
        )
        for expected in ["choose", "Beijing"]:
            task = await agent.tick(access, key)
            assert task.status == "waiting" and expected in task.questions[0].question, task
            assert "Beijing" not in writes
            if expected == "Beijing":
                receipts = (await agent.trace(access, key))["receipts"]
                assert [r["status"] for r in receipts.values()] == ["uncertain"], receipts
            await agent.answer(access, key, {task.questions[0].id: "批准"})
        task = await agent.tick(access, key)
        assert task.result == "verified" and writes.count("Beijing") == 1, task
        receipts = (await agent.trace(access, key))["receipts"]
        assert [r["status"] for r in receipts.values()] == ["succeeded"], receipts


async def main():
    async def reject(messages, info, flow):
        if len(messages) == 1:
            return call("unsafe_form")
        assert "safely declined" in str(messages) and "Enter a password" not in str(messages)
        assert not flow.pending
        return done()

    assert (await execute("unsafe", reject, start=True)).result == "verified"
    await exercise_forms("choose")
    await exercise_forms("remote_question")
    assert writes == ["Suzhou", "Suzhou"], writes
    await self_answer()
    await self_answer(decline=True)
    assert writes == ["Suzhou", "Suzhou", "Guangzhou"], writes
    step = 0

    async def model(messages, info, flow):
        nonlocal step
        step += 1
        if step == 1:
            return call("remote")
        assert "remote result" in str(messages), str(messages)[-680:]
        return done()

    bridge._POLL_SECONDS = 0.3
    first = await execute("async", model, start=True)
    assert first.status == "paused", first
    second = await execute("async", model)
    assert second.status == "paused" and step == 1, second
    release.set()
    bridge._POLL_SECONDS = 4
    last = await execute("async", model)
    assert last.result == "verified" and started == ["remote"], (last, started)
    step = 0
    fast = await execute("fast", model, start=True)
    assert fast.result == "verified" and len(started) == 2
    release.clear()
    step = 0
    bridge._POLL_SECONDS = 0.35
    scheduled = await execute("scheduled", model, start=True, background=True)
    assert scheduled.status == "queued" and scheduled.due > time.time(), scheduled
    release.set()
    bridge._POLL_SECONDS = 4
    finished = await execute("scheduled", model, background=True)
    assert finished.result == "verified" and len(started) == 3, finished
    release.clear()
    step = 0
    bridge._POLL_SECONDS = 0.35
    await execute("drift", model, start=True)
    await execute("drift", model, headers={"x-test": "beta"}, blocked=True)
    assert step == 1 and len(started) == 4
    async with SQLiteStore(Path("db")) as database:
        agent = Atlas(storage=database, authorize=lambda *_: True)
        entry = {"test": {"url": url, "headers": {"x-test": "alpha"}}}
        with Path("env.toml").open("x", encoding="utf-8") as config:
            config.write("config_version=2\n")
        with Path("mcp.json").open("x", encoding="utf-8") as config:
            config.write(json.dumps(entry))
        assert not await bridge.cancel_remote(agent, access, "drift")
        await agent.cancel(access, "drift")
        assert "已请求远端" in await bridge.cancel_remote(agent, access, "drift")
    release.set()
    await exercise_qq_approvals()


sock = socket.socket()
sock.bind(("127.0.0.1", 0))
url = f"http://127.0.0.1:{sock.getsockname()[1]}/mcp"
server = uvicorn.Server(uvicorn.Config(api.http_app(), log_level="error"))
thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
thread.start()
try:
    until = time.monotonic() + 10
    while not server.started and thread.is_alive() and time.monotonic() < until:
        time.sleep(0.01)
    assert server.started
    asyncio.run(main())
finally:
    release.set()
    server.should_exit = True
    thread.join(timeout=10)
    sock.close()
