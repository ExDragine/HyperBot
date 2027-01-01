# ruff: noqa: S101
"""Exercise the actual ACP network transport and SDK with local, deterministic models."""

import asyncio
import json
import os
import sys
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from acp import RequestError
from websockets.exceptions import InvalidStatus

from core.application.qq.group_turn import GroupRun
from core.application.qq.private_turn import PrivateChatRun
from core.application.qq.qq_turn import bind_turn
from core.application.qq.scheduled_job import run_scheduled_prompt
from core.bridge.client import AcpClient, AcpRuntime, Host
from core.bridge.endpoint import Endpoint
from core.bridge.files import attachment_path, bind_upload
from core.bridge.platform import Turn
from core.contracts import ConversationRef, Participant
from core.contracts.runtime import AgentRuntimeRequest
from core.contracts.tasks import ScheduledJob
from test.integration.acp_service import HarnessServer

_MODEL = """
import asyncio, os
from unittest.mock import AsyncMock
from core.runtime import cognitive
from test.configuration import overrides
from test.integration.scripted_model import answer, scripted_model
from pydantic_ai.messages import ToolReturnPart
from pathlib import Path

overrides().SYSTEM_PROMPT = 'hello {name}'
overrides().QQ_WEEKLY_USD_LIMIT = 7
cognitive.detect_browser_capture_intent = AsyncMock(return_value=set())
def follow(messages, info):
    values = [part.content for msg in messages for part in msg.parts if isinstance(part, ToolReturnPart)]
    return answer(str(os.getpid()) + " / " + str(values[-1]))

def make_model(**kwargs):
    def step(messages, info):
        names = {tool.name for tool in info.function_tools}
        if "get_weekly_quota" not in names:
            return answer("restricted")
        return answer(tool_calls=[dict(name="get_weekly_quota", id="same-call-id", args={})])
    return scripted_model([step, follow])

cognitive.create_agent_model = make_model

"""


@pytest.fixture(autouse=True)
def real_qq_registry(monkeypatch, tmp_path):
    # Replace only the suite's empty module stub with the installed QQ tool functions.
    monkeypatch.delitem(sys.modules, "tools", raising=False)
    monkeypatch.delitem(sys.modules, "tools.agent_tools", raising=False)
    (tmp_path / "mcp.json").write_text("{}", encoding="utf8")


def request(user="42"):
    return AgentRuntimeRequest(
        session_id=f"dm-{user}", workspace_key=f"dm-{user}", prompt="quota", user_id=user,
        conversation=ConversationRef("qq", "7", "private", user), principal=Participant(user, "name"),
        capabilities=frozenset({"platform:qq", "qq:tools"}),
    )


def services():
    async def quota(user):
        return "quota-" + user

    return SimpleNamespace(
        is_bot_owner=lambda user: False, weekly_quota_text=AsyncMock(side_effect=quota),
        group_wake_word=lambda group: "bot", recalled_attachment_paths=AsyncMock(return_value=[]),
    )


@pytest.mark.asyncio
async def test_acp_harness_real_tool_callbacks_and_scheduled_grants(monkeypatch, tmp_path):
    monkeypatch.setenv("HYPERBOT_LOGFIRE_ENABLED", "false")
    monkeypatch.setenv("HYPERBOT_CONFIG", str(tmp_path / "env.toml"))
    server = HarnessServer(_MODEL)
    process = await server.start()
    host = services()

    async def nested_quota(user):
        # Exercise a reverse QQ tool that itself needs an ACP operation.
        balance = await process.operation("quota/remaining", user=user)
        assert float(balance["remaining"]) == 7
        return "quota-" + user

    host.weekly_quota_text.side_effect = nested_quota
    runtime = AcpRuntime(host, client=process)

    async def chat(user):
        scope = PrivateChatRun(user, input_text="quota")
        with bind_turn(scope):
            result = await runtime.prompt(request(user))
        assert result.status == "success", result
        pid, output = result.text.split(" / ", 1)
        assert int(pid) != os.getpid() and output == "quota-" + user
        assert await scope.file_verifier.current()
        await scope.delivery_hooks.delivered({"13"}, True)
        await scope.delivery_hooks.close()
        return pid

    try:
        rejected = AcpClient(replace(process.endpoint, token="x" * 32))
        try:
            with pytest.raises(InvalidStatus) as denied:
                await rejected.connection()
            assert denied.value.response.status_code == 401
        finally:
            await rejected.close()
        # A Windows venv launcher may have its own PID in addition to the Python child.
        first, second = await asyncio.gather(chat("42"), chat("43"))
        assert first == second
        assert host.weekly_quota_text.await_count == 2
        job = ScheduledJob("42", "group", "88", "weather", "final", False)
        result = await run_scheduled_prompt(runtime, "timer", "7", job)
        assert result.text == "restricted"
        assert host.weekly_quota_text.await_count == 2
        assert not process.host.turns
    finally:
        await server.close()


@pytest.mark.asyncio
async def test_file_transfer_requires_scoped_virtual_paths(tmp_path):
    with bind_turn(PrivateChatRun("42")):
        turn = Turn(request(), services())
        with pytest.raises(PermissionError, match="Unbound"):
            await turn.handle("qq/attachment", {"path": "/memory/dm-42/files/private.txt"})
    for path in ("/memory/dm-43/files/x", "/memory/dm-42/files/../SOUL.md", "/memory/dm-42/SOUL.md"):
        with pytest.raises(PermissionError):
            attachment_path(tmp_path, "dm-42", path)
    with pytest.raises(PermissionError):
        bind_upload({"file_uri": "file:///env.toml"}, None, tmp_path)


def test_plaintext_is_never_allowed(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for name in ("CA", "CERT", "KEY"):
        monkeypatch.delenv("ACP_TLS_" + name, raising=False)
    monkeypatch.setenv("ACP_TOKEN", "x" * 32)
    for server, host in ((True, "0.0.0.0"), (False, "harness"), (False, "127.0.0.1")):  # noqa: S104 - explicitly rejected
        monkeypatch.setenv("ACP_HOST", host)
        with pytest.raises(ValueError, match="mutual TLS"):
            Endpoint.load(server=server)


@pytest.mark.asyncio
async def test_qq_callback_requires_a_matching_capability():
    host = services()
    quota = {"call": "a", "name": "get_weekly_quota", "args": {}}
    with bind_turn(PrivateChatRun("42")):
        for caps in [(), ("qq:system",), ("qq:unknown",)]:
            turn = Turn(replace(request(), capabilities=frozenset(caps)), host)
            with pytest.raises(PermissionError):
                await turn.handle("qq/tool", quota)
        turn = Turn(replace(request(), allow_local_tools=False), host)
        with pytest.raises(PermissionError):
            await turn.handle("qq/tool", quota)
        for cap in ("qq:message", "qq", "platform:qq"):
            turn = Turn(replace(request(), capabilities=frozenset({cap})), host)
            assert (await turn.handle("qq/tool", quota))["content"] == "quota-42"
    assert host.weekly_quota_text.await_count == 3


@pytest.mark.asyncio
async def test_qq_reverse_calls_reject_cross_turn_and_untrusted_operations():
    service = services()
    host = Host()
    with bind_turn(GroupRun("42", 9, bot_id="7")):
        req = replace(request(), conversation=ConversationRef("qq", "7", "group", "9"), workspace_key="group-9")
        turn = Turn(req, service)
        with pytest.raises(PermissionError):
            Turn(replace(req, workspace_key="dm-42"), service)
        host.turns["grant"] = turn
    for name, args in [
        ("set_group_name", {"new_group_name": "changed"}),
        ("get_group_info", {"group_id": 10}),
        ("get_weekly_quota", {"context": {"user_id": "8"}}),
        ("get_cookies", {}), ("get_deepseek_api_balance", {}), ("__getattribute__", {}),
    ]:
        with pytest.raises(PermissionError):
            await turn.handle("qq/tool", {"call": name, "name": name, "args": args})
    call = {"sessionId": "grant", "call": "a", "name": "get_weekly_quota", "args": {}}
    assert (await host.ext_method("qq/tool", call))["content"] == "quota-42"
    with pytest.raises(PermissionError):
        await turn.handle("qq/tool", call)
    host.turns.clear()
    with pytest.raises(RequestError, match="Invalid params"):
        await host.ext_method("qq/tool", call)
    service.weekly_quota_text.assert_awaited_once_with("42")


_BOUNDARY = """
import asyncio, os
from pathlib import Path
from core.bridge.worker import WorkerTurn
from core.contracts import AgentArtifact
from core.contracts.runtime import AgentRuntimeResult
from core.contracts.transcript import reply
from core.contracts.recovery import GroupSources
from core.application.news.schemas import NewsPayload
import acp

class Hooks:
    async def current(self):
        return not Path('stale').exists()
    async def clear_recovery(self):
        Path('confirmed').write_text('yes')

async def execute(self, req):
    if self.grant.progress:
        from core.contracts import ProgressEvent
        await self.progress(ProgressEvent("thinking", "working", {"step": 1}))
    if req.prompt == 'wait':
        with Path('started').open('a') as file:
            file.write('x')
        try:
            await asyncio.Event().wait()
        finally:
            Path('cancelled').touch()
    if req.prompt == 'exit':
        with Path('attempts').open('a') as f:
            f.write('x')
        os._exit(23)
    if req.job_prompt == 'daily-news':
        payload = req.output_schema.model_validate(dict(top_stories=[dict(
            title='news', summary='summary', category='event', evidence=[dict(article_id='a',quote='quoted news evidence')])],
            worth_reading=[]))
        return AgentRuntimeResult('report', structured_output=payload, messages=(reply('source'),))
    self.scope.file_verifier = Hooks()
    self.scope.on_recovery(Hooks())
    self.scope.low_weekly_quota = True
    if self.grant.profile == 'group':
        group = self.scope.checkpoint
        if not await group.inherit(GroupSources(trigger_id=1, sequences={'12'})):
            raise PermissionError
        group.bind_delivery(lambda sources: Path('sources').write_text(sources.model_dump_json()))
    return AgentRuntimeResult(req.prompt, artifacts=(AgentArtifact('video',req.video_inputs[0],'video/mp4'),))

WorkerTurn.execute = execute

"""


@pytest.mark.asyncio
async def test_acp_cancel_disconnect_no_replay_and_next_turn(tmp_path):
    server = HarnessServer(_BOUNDARY)
    process = await server.start()
    runtime = AcpRuntime(services(), client=process)
    try:
        with bind_turn(PrivateChatRun("42")):
            task = asyncio.create_task(runtime.prompt(replace(request(), prompt="wait")))
            async with asyncio.timeout(35):
                while not (tmp_path / "started").exists() and not task.done():
                    await asyncio.sleep(0.03)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            async with asyncio.timeout(5):
                while not (tmp_path / "cancelled").exists():
                    await asyncio.sleep(0.03)
        assert not process.host.turns
        original = server.process
        with bind_turn(PrivateChatRun("42")), pytest.raises(ConnectionError):
            await runtime.prompt(replace(request(), prompt="exit"))
        assert process.host.disconnected and not process.host.turns
        await asyncio.wait_for(original.wait(), 10)
        await server.start()
        scope = PrivateChatRun("42")
        with bind_turn(scope):
            result = await runtime.prompt(replace(request(), prompt="new", video_inputs=(b"\xff",)))
        assert result.text == "new" and server.process is not original
        assert (tmp_path / "attempts").read_text() == "x"
        (tmp_path / "stale").touch()
        assert not await scope.file_verifier.current()
        await scope.delivery_hooks.close()
        assert not (tmp_path / "confirmed").exists()
    finally:
        await server.close()


@pytest.mark.asyncio
async def test_acp_group_receipt_and_news(tmp_path):
    from core.application.news.schemas import NewsPayload
    from core.application.qq.checkpoints import GroupCheckpoint
    from core.contracts.recovery import GroupSources

    server = HarnessServer(_BOUNDARY)
    process = await server.start()
    runtime = AcpRuntime(services(), client=process)
    authorize = AsyncMock(return_value=True)
    checkpoint = GroupCheckpoint(GroupSources(trigger_id=2, sequences={"13"}), authorize)
    scope = GroupRun("42", 9, bot_id="7", checkpoint=checkpoint)
    video = bytes(range(256)) * 1024
    try:
        reporter = AsyncMock()
        with bind_turn(scope):
            result = await runtime.prompt(replace(
                request(), conversation=ConversationRef("qq", "7", "group", "9"), workspace_key="group-9",
                prompt="你好", video_inputs=(video,),
            ), progress_reporter=reporter)
        from core.contracts import ProgressEvent
        reporter.assert_awaited_once_with(ProgressEvent("thinking", "working", {"step": 1}))
        assert result.text == "你好" and result.artifacts[0].data == video
        assert scope.low_weekly_quota and await scope.file_verifier.current()
        authorize.assert_awaited_once_with(GroupSources(trigger_id=1, sequences={"12"}))
        assert not (tmp_path / "confirmed").exists()
        await scope.delivery_hooks.delivered({"14"}, True)
        await scope.delivery_hooks.close()
        assert (tmp_path / "confirmed").exists()
        saved = GroupSources.model_validate_json((tmp_path / "sources").read_bytes())
        assert saved.sequences == {"12", "13", "14"} and saved.trigger_id == 1
        news = await runtime.prompt(AgentRuntimeRequest(
            prompt="draft", job_prompt="daily-news", output_schema=NewsPayload,
            allow_local_tools=False, include_messages=True,
        ))
        assert isinstance(news.structured_output, NewsPayload) and news.messages[0].text == "source"
    finally:
        await server.close()


@pytest.mark.asyncio
async def test_v2_accepts_before_completion_and_deduplicates(tmp_path):
    from acp.experimental import v2

    from core.bridge.wire import META, encode_request

    server = HarnessServer(_BOUNDARY)
    process = await server.start()
    try:
        conn, host = await process.connection()
        assert isinstance(conn, v2.ClientSideConnection) and v2.PROTOCOL_VERSION == 2
        assert not (await conn.list_sessions()).sessions
        sid = (await conn.new_session(cwd="/")).session_id
        req = replace(request(), prompt="wait")
        with bind_turn(PrivateChatRun("42")):
            turn = Turn(req, services())
        host.turns[sid] = turn
        completed = host.completed[sid] = asyncio.get_running_loop().create_future()
        blocks, metadata = encode_request(req)
        params = {
            "session_id": sid, "prompt": blocks, "idempotency_key": "same",
            META: {"request": metadata, "grant": turn.grant.model_dump(mode="json")},
        }
        async with asyncio.timeout(10):
            accepted = await conn.prompt(**params)
            while not (tmp_path / "started").exists() or sid not in host.inserted:
                await asyncio.sleep(0.01)
            assert accepted.message_id == host.inserted[sid] and not completed.done()
            assert (await conn.prompt(**params)).message_id == accepted.message_id
            assert (tmp_path / "started").read_text() == "x"
            await conn.cancel_session(session_id=sid)
            assert (await completed).stop_reason == "cancelled"
            await conn.close_session(session_id=sid)
    finally:
        await server.close()


@pytest.mark.asyncio
async def test_v1_rejected_even_with_valid_qq_extension():
    from core.bridge.wire import META

    server = HarnessServer(_BOUNDARY)
    process = await server.start()
    try:
        endpoint = process.endpoint
        async with asyncio.timeout(10):
            from websockets.asyncio.client import connect
            from websockets.exceptions import InvalidStatus

            with pytest.raises(InvalidStatus) as error:
                async with connect(endpoint.url + "/invalid", ssl=endpoint.tls, additional_headers=endpoint.headers, proxy=None):
                    pytest.fail("unexpected upgrade")
            assert error.value.response.status_code == 404
            async with connect(endpoint.url, ssl=endpoint.tls, additional_headers=endpoint.headers, proxy=None) as socket:
                payload = {
                    "jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {
                        "protocolVersion": 1, "info": {"name": "old-client", "version": "1"},
                        "capabilities": {"_meta": {META: True}},
                    },
                }
                await socket.send(json.dumps(payload))
                reply = json.loads(await socket.recv())
                assert reply["id"] == 1 and "error" in reply and "result" not in reply
    finally:
        await server.close()


@pytest.mark.asyncio
async def test_wss_requires_client_certificate_and_websocket_upgrade():
    import ssl

    from websockets.asyncio.client import connect
    from websockets.exceptions import InvalidHandshake, InvalidStatus

    server = HarnessServer(_BOUNDARY)
    process = await server.start()
    try:
        endpoint = process.endpoint
        anonymous = ssl.create_default_context(cafile=server.certs / "bot/ca.pem")
        async with asyncio.timeout(10):
            with pytest.raises((OSError, InvalidHandshake)):
                async with connect(endpoint.url, ssl=anonymous, proxy=None):
                    pytest.fail("missing client certificate")
            with pytest.raises(InvalidStatus) as rejected:
                async with connect(endpoint.url, ssl=endpoint.tls, additional_headers=endpoint.headers, origin="https://example.org", proxy=None):
                    pytest.fail("browser origin accepted")
            assert rejected.value.response.status_code == 403

            # A valid TLS identity cannot use the former line-delimited RPC transport.
            reader, writer = await asyncio.open_connection(endpoint.host, endpoint.port, ssl=endpoint.tls)
            try:
                writer.write(b'{"jsonrpc":"2.0","id":1,"method":"initialize"}\n')
                await writer.drain()
                line = await reader.readline()
                assert not line or line.startswith(b"HTTP/1.1 400")
            finally:
                writer.close()
                await writer.wait_closed()
    finally:
        await server.close()


@pytest.mark.asyncio
async def test_plain_acp_peer_without_hyperbot_metadata(tmp_path, monkeypatch):
    """Exercise public v2 JSON messages without the bot transport or codec."""
    from websockets.asyncio.client import connect

    monkeypatch.setenv("HYPERBOT_CONFIG", str(tmp_path / "env.toml"))
    server = HarnessServer(_MODEL)
    process = await server.start()
    endpoint = process.endpoint
    try:
        async with asyncio.timeout(40), connect(
            endpoint.url, ssl=endpoint.tls, additional_headers=endpoint.headers, proxy=None,
        ) as socket:
            async def send(index, method, **params):
                await socket.send(json.dumps({"jsonrpc": "2.0", "method": method, "id": index, "params": params}))

            async def read():
                return json.loads(await socket.recv())

            await send(1, "initialize", protocolVersion=2, info={"name": "independent-client", "version": "1"})
            result = (await read())["result"]
            assert result["protocolVersion"] == 2 and "image" in result["capabilities"]["session"]["prompt"]
            await send(2, "_quota/remaining", user="42")
            assert (await read())["error"]["code"] == -32601
            await send(3, "session/new", cwd="/")
            sid = (await read())["result"]["sessionId"]
            text = [{"type": "text", "text": "hello"}]
            await send(4, "session/prompt", sessionId=sid, prompt=text, _meta={"hyperbot.qq/v3": {}})
            assert (await read())["error"]["code"] == -32602
            await send(5, "session/prompt", sessionId=sid, prompt=text)
            accepted = inserted = final = None
            idle = False
            while not (idle and accepted):
                message = await read()
                if message.get("id") == 5:
                    accepted = message["result"]["messageId"]
                    continue
                assert message["method"] == "session/update"
                update = message["params"]["update"]
                match update["sessionUpdate"]:
                    case "user_message":
                        inserted = update["messageId"]
                    case "agent_message":
                        final = update["content"][0]["text"]
                    case "state_update" if update["state"] == "idle":
                        assert update["stopReason"] == "end_turn" and not update.get("_meta")
                        idle = True
            assert inserted == accepted and final == "restricted"
            await send(6, "session/close", sessionId=sid)
            assert "result" in await read()
    finally:
        await server.close()


def test_acp_media_uses_public_content_blocks():
    from acp.experimental.v2 import schema

    from core.bridge.wire import decode_request, decode_result, encode_request, encode_result
    from core.contracts.models import AgentArtifact
    from core.contracts.runtime import AgentRuntimeMedia, AgentRuntimeResult

    image = AgentRuntimeMedia("image", b"image", "image/png", name="image.png")
    audio = AgentRuntimeMedia("audio", b"sound", "audio/wav")
    req = replace(request(), images=(image,), image_inputs=(image.data,), audio=(audio,), video_inputs=(b"movie",))
    blocks, meta = encode_request(req)
    assert [b.type for b in blocks] == ["text", "image", "audio", "resource"]
    assert not {"images", "audio", "image_inputs", "audio_inputs", "video_inputs"} & meta.keys()
    assert decode_request(blocks, meta) == req
    result = AgentRuntimeResult("hello", artifacts=(
        AgentArtifact("image", image.data, image.mime_type),
        AgentArtifact("file", b"PDF", "application/pdf", name="test.pdf"),
        AgentArtifact("audio", b"", "audio/wav", url="https://example.org/song.wav"),
        AgentArtifact("emoji", b"", "", emoji_id="42"),
    ))
    blocks, meta = encode_result(result)
    assert [b.type for b in blocks] == ["text", "image", "resource", "resource_link", "resource"]
    assert "artifacts" not in meta and decode_result(blocks, meta) == result
    with pytest.raises(ValueError):
        decode_result([schema.ResourceContentBlock(name="private", uri="file:///env.toml")], meta)
    with pytest.raises(ValueError):
        decode_result(blocks, {**meta, "artifacts": []})
