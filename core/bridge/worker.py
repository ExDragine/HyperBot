"""Standalone ACP service. Run with python -m core.bridge.worker."""

import argparse
import asyncio
import json
import logging
import os
import sys
from contextlib import AsyncExitStack, nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast
from uuid import uuid4

import acp
from acp.experimental import v2
from acp.experimental.v2 import schema
from pydantic_core import to_jsonable_python
from websockets.asyncio.server import serve as serve_websocket

from core.application.qq.checkpoints import GroupCheckpoint
from core.application.qq.group_turn import GroupRun
from core.application.qq.private_turn import SCHEDULED_SCOPES, PrivateChatRun, PrivateRun
from core.application.qq.qq_turn import bind_turn
from core.concurrency import agent_timeout, conversation_workspace_key
from core.contracts.ens_gate import _ens_prefix
from core.contracts.models import ConversationRef
from core.contracts.qq import QqServices
from core.contracts.runtime import AgentRuntimeRequest
from core.contracts.tools import ToolFailure, host_tool
from core.infrastructure.configs import RuntimeConfig, config_scope, current_config
from core.infrastructure.paths import state_dir

from .endpoint import ACP_PATH, Endpoint, WebSocketTransport
from .files import inline_artifacts, receive, upload
from .wire import LIMIT, META, Grant, decode_request, encode_result

logger = logging.getLogger(__name__)


class WorkerTurn:
    """The worker never has a bot. Every live operation is scoped to this ACP turn."""

    def __init__(self, client, sid: str, req: AgentRuntimeRequest, grant: Grant):
        self.client, self.sid, self.grant = client, sid, grant
        self.recovery = None
        self.scope = self._scope(req)
        self.key = req.workspace_key or ""
        self.loaded: set[str] = set()
        self.verified = False
        self.confirmation = None
        self.confirm_lock = asyncio.Lock()

    def _scope(self, req):
        g, chat, actor = self.grant, req.conversation, req.user_id
        if g.profile == "chat":
            if not chat or chat.platform == "qq" or req.job_prompt or req.workspace_key:
                raise PermissionError("Invalid independent chat")
            return None
        if g.profile == "news":
            if req.job_prompt != "daily-news" or req.allow_local_tools or chat or actor:
                raise PermissionError("Invalid news request")
            return None
        if not actor or not chat or chat.platform != "qq" or not chat.account_id or chat.kind not in ("private", "group"):
            raise PermissionError("Invalid QQ identity")
        group = int(chat.conversation_id) if chat.kind == "group" else None
        if req.workspace_key != conversation_workspace_key(actor, group) or req.group_id not in (None, group):
            raise PermissionError("Invalid workspace or group")
        if g.profile == "scheduled":
            if req.job_prompt != "scheduled-task" or req.include_messages or req.allow_silent_reply:
                raise PermissionError("Invalid scheduled job")
            if group is None:
                return PrivateRun(actor, scopes=SCHEDULED_SCOPES)
            return GroupRun(actor, group, bot_id=chat.account_id, scheduled=True)
        return self._foreground(req, chat, actor, group)

    def _foreground(self, req, chat, actor, group):
        g = self.grant
        if req.job_prompt or not req.principal or req.principal.id != actor or req.include_messages:
            raise PermissionError("Invalid foreground grant")
        if group is None:
            if g.profile != "private" or chat.conversation_id != actor or g.sources:
                raise PermissionError("Invalid private grant")
            return PrivateChatRun(actor, input_text=g.input_text, on_recovery=self.remember)
        if g.profile != "group" or g.owner or (g.sources and req.allow_silent_reply):
            raise PermissionError("Invalid group grant")
        return GroupRun(
            actor, group, bot_id=chat.account_id, addressed=not req.allow_silent_reply,
            input_text=g.input_text, on_recovery=self.remember,
            checkpoint=GroupCheckpoint(g.sources, self.inherit) if g.sources else None,
        )

    def remember(self, recovery):
        self.recovery = recovery

    async def host(self, method, **params):
        return await self.client.ext_method("qq/" + method, {"sessionId": self.sid, **params})

    async def inherit(self, prior):
        return (await self.host("inherit", prior=prior.model_dump(mode="json")))["allowed"] is True

    def group_wake_word(self, group_id):
        return self.grant.wake

    def is_bot_owner(self, user_id):
        return self.grant.owner and self.scope.user_id == user_id

    async def recalled_attachment_paths(self, bot_id, group_id):
        return (await self.host("recalled"))["paths"]

    async def transfer(self, paths):
        for virtual in paths:
            if virtual in self.loaded:
                continue
            reply = await self.host("attachment", path=virtual)
            if "data" in reply:
                root = Path(self.scope.attachment_dir).parent
                await asyncio.to_thread(receive, root, self.key, virtual, reply["data"])
                self.loaded.add(virtual)

    async def tool(self, name, args, call, context):
        from core.capabilities.tool_registry import ToolResult

        payload = await upload(args, context)
        reply = await self.host("tool", name=name, args=to_jsonable_python(args), call=call, upload=payload)
        await self.transfer(reply.get("attachments", ()))
        if "failure" in reply:
            return ToolFailure(reply["failure"])
        if "error" in reply:
            error = {"transport": ConnectionError, "invalid": ValueError, "denied": PermissionError}
            raise error.get(reply["error"], RuntimeError)("QQ tool failed")
        if reply.get("artifact") is not None:
            return ToolResult(reply["content"], reply["artifact"])
        return reply["content"]

    async def progress(self, event):
        await self.client.session_update(
            session_id=self.sid,
            update=schema.SessionNotice(
                severity="info", title=event.type, description=event.message or None,
                field_meta={META: {"type": event.type, "detail": event.detail}},
            ),
        )

    async def execute(self, request):
        from core.runtime.cognitive import ChatEngine
        from core.runtime.runtime_gateway import HyperBotRuntime

        engine = ChatEngine(qq_services=cast(QqServices, self), config=current_config())
        with bind_turn(self.scope), _ens_prefix.set(self.grant.prefix), host_tool.set(self.tool):
            return await HyperBotRuntime(engine).prompt(
                request, progress_reporter=self.progress if self.grant.progress else None,
            )

    async def verify(self):
        verifier = self.scope.file_verifier
        self.verified = verifier is None or await verifier.current()
        return {"valid": self.verified}

    async def confirm(self, params):
        sequences, success = params["sequences"], params["success"]
        if (not self.verified or not isinstance(success, bool) or not isinstance(sequences, list)
                or not all(isinstance(seq, str) for seq in sequences)):
            raise PermissionError("No verified delivery")
        receipt = (frozenset(sequences), success)
        async with self.confirm_lock:
            if self.confirmation is not None:
                if receipt != self.confirmation:
                    raise PermissionError("Conflicting delivery confirmation")
                return {}
            if isinstance(self.scope, GroupRun) and self.scope.checkpoint:
                self.scope.checkpoint.record_delivery(set(sequences))
            if self.recovery and success:
                await self.recovery.clear_recovery()
            self.confirmation = receipt
            return {}


class HarnessAgent:
    """ACP owns transport and cancellation. QQ owns the confirmed conversation history."""

    def __init__(self):
        self.pending: dict[str, asyncio.TimerHandle] = {}
        self.running: dict[str, asyncio.Task] = {}
        self.delivery: dict[str, WorkerTurn] = {}
        self.timers: dict[str, asyncio.TimerHandle] = {}
        self.accepted: dict[str, tuple[str | None, str]] = {}
        self.initialized = False
        self.qq_extensions = False

    def on_connect(self, conn):
        self.client = conn

    async def initialize(self, protocol_version, capabilities=None, **kwargs):
        if self.initialized or protocol_version != v2.PROTOCOL_VERSION:
            raise acp.RequestError.invalid_params()
        advertised = (capabilities.field_meta or {}) if capabilities else {}
        self.qq_extensions = advertised.get(META) is True
        if any(key.startswith("hyperbot.qq/") for key in (*advertised, *kwargs)) and not self.qq_extensions:
            raise acp.RequestError.invalid_params()
        self.initialized = True
        prompt = schema.PromptCapabilities(
            image=schema.PromptImageCapabilities(), audio=schema.PromptAudioCapabilities(),
            embedded_context=schema.PromptEmbeddedContextCapabilities() if self.qq_extensions else None,
        )
        return schema.InitializeResponse(
            protocol_version=v2.PROTOCOL_VERSION,
            info=schema.Implementation(name="hyperbot-harness", version="0.2.0"),
            capabilities=schema.AgentCapabilities(
                session=schema.SessionCapabilities(prompt=prompt), field_meta={META: True} if self.qq_extensions else None,
            ),
        )

    async def list_sessions(self, **kwargs):
        # A grant is live only on its originating connection. There are no saved sessions.
        return schema.ListSessionsResponse(sessions=[])

    async def resume_session(self, session_id, **kwargs):
        raise acp.RequestError.invalid_params()

    async def new_session(self, cwd, mcp_servers=None, **kwargs):
        if not self.initialized or mcp_servers or any(
            kwargs.get(key) for key in ("config_options", "system_prompt", "additional_directories")
        ):
            raise PermissionError("Unsupported ACP session configuration")
        sid = uuid4().hex
        self.pending[sid] = asyncio.get_running_loop().call_later(120, self.pending.pop, sid, None)
        return schema.NewSessionResponse(session_id=sid)

    def _expire(self, sid):
        self.accepted.pop(sid, None)

        self.delivery.pop(sid, None)
        for timers in (self.pending, self.timers):
            if handle := timers.pop(sid, None):
                handle.cancel()

    async def cancel_session(self, session_id, **kwargs):
        if task := self.running.get(session_id):
            if not task.cancelling():
                # Let a newly accepted task start and install its cancellation handler.
                asyncio.get_running_loop().call_soon(task.cancel)
            await asyncio.gather(task, return_exceptions=True)
            self.running.pop(session_id, None)
        self.delivery.pop(session_id, None)
        if pending := self.pending.pop(session_id, None):
            pending.cancel()

    async def close_session(self, session_id, **kwargs):
        await self.cancel_session(session_id)
        self._expire(session_id)
        return schema.CloseSessionResponse()

    @staticmethod
    def _standard_request(sid, prompt, kwargs):
        # A plain ACP peer never specifies a QQ identity, workspace or tool grants.
        if any(key.startswith("hyperbot.qq/") for key in kwargs):
            raise ValueError("Missing extension negotiation")
        for block in prompt:
            if not isinstance(block, (schema.TextContentBlock, schema.ImageContentBlock, schema.AudioContentBlock)):
                raise ValueError("Unsupported prompt block")
            if META in (block.field_meta or {}):
                raise ValueError("Unexpected QQ metadata")
        return decode_request(prompt, {
            "schema": None, "conversation": ConversationRef("acp", "harness", "private", sid),
            "allow_local_tools": False, "allow_native_web_search": False,
        })

    async def prompt(self, session_id, prompt, idempotency_key=None, **kwargs):
        if previous := self.accepted.get(session_id):
            if idempotency_key is not None and previous[0] == idempotency_key:
                return schema.PromptResponse(message_id=previous[1])
            raise acp.RequestError.invalid_params()
        if session_id not in self.pending:
            raise PermissionError("Expired or used session")
        sid = session_id
        try:
            if self.qq_extensions:
                meta = kwargs[META]
                req = decode_request(prompt, meta["request"])
                grant = Grant.model_validate(meta["grant"])
            else:
                meta = {}
                req = self._standard_request(sid, prompt, kwargs)
                grant = Grant(profile="chat")
            turn = WorkerTurn(self.client, sid, req, grant)
        except (KeyError, TypeError, ValueError, PermissionError):
            raise acp.RequestError.invalid_params() from None
        self.pending.pop(sid).cancel()
        message_id = uuid4().hex
        self.accepted[sid] = (idempotency_key, message_id)
        self.running[sid] = asyncio.create_task(self._run(sid, turn, req, meta, message_id, prompt))
        return schema.PromptResponse(message_id=message_id)

    async def _run(self, sid, turn, req, meta, message_id, prompt):
        grant = turn.grant
        try:
            await self.client.session_update(session_id=sid, update=schema.RunningSessionStateUpdate())
            await self.client.session_update(
                session_id=sid, update=schema.UserMessageUpdate(message_id=message_id, content=prompt),
            )
            timeout = meta.get("remaining")
            async with agent_timeout(timeout) if timeout is not None else nullcontext():
                if grant.profile in ("private", "group"):
                    with TemporaryDirectory(prefix="acp-turn-") as directory:
                        attachments = Path(directory) / str(req.workspace_key)
                        attachments.mkdir()
                        turn.scope.attachment_dir = str(attachments)
                        await turn.transfer(grant.attachments)
                        result = await turn.execute(req)
                        workspace = state_dir().absolute() / "sandbox" / "workspaces" / str(req.workspace_key)
                        result = await inline_artifacts(result, (attachments, workspace))
                else:
                    result = await turn.execute(req)
                    if any(item.path for item in result.artifacts):
                        if not req.workspace_key:
                            raise PermissionError("No attachment mount")
                        workspace = state_dir().absolute() / "sandbox" / "workspaces" / req.workspace_key
                        result = await inline_artifacts(result, (workspace,))
            content, data = encode_result(result)
            if content:
                await self.client.session_update(
                    session_id=sid, update=schema.AgentMessageUpdate(
                        message_id=uuid4().hex, content=content,
                    ),
                )
            foreground = grant.profile in ("private", "group")
            if foreground:
                self.delivery[sid] = turn
            details = {META: {"result": data, "low": bool(foreground and turn.scope.low_weekly_quota)}}
            update = schema.IdleSessionStateUpdate(
                stop_reason="end_turn", field_meta=details if self.qq_extensions else None,
            )
        except asyncio.CancelledError:
            update = schema.IdleSessionStateUpdate(stop_reason="cancelled")
        except Exception as exc:
            logger.warning("ACP prompt failed (%s)", type(exc).__name__)
            update = schema.IdleSessionStateUpdate(stop_reason="error")
        self.timers[sid] = asyncio.get_running_loop().call_later(1800, self._expire, sid)
        try:
            await self.client.session_update(session_id=sid, update=update)
        except Exception:
            await self.client.close()
        finally:
            self.running.pop(sid, None)

    async def ext_method(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if not self.initialized or not self.qq_extensions:
            raise acp.RequestError.method_not_found(method)
        if method in ("qq/verify", "qq/delivered"):
            turn = self.delivery[params["sessionId"]]
            if method == "qq/verify":
                return await turn.verify()
            return await turn.confirm(params)
        from .operations import run_operation

        return await run_operation(method, params)


async def serve(*, ready=None, config: RuntimeConfig | None = None, stdio=False):
    with config_scope(config or current_config()):
        await _serve(ready=ready, stdio=stdio)


async def _handle(socket=None):
    agent = HarnessAgent()

    async def expire():
        await asyncio.sleep(15)
        if socket is not None and not agent.initialized:
            await socket.close(1008, "ACP initialization required")

    timeout = asyncio.create_task(expire()) if socket is not None else None
    try:
        if socket is None:
            await v2.run_agent(agent, stdio_buffer_limit_bytes=LIMIT)
        else:
            await v2.run_agent(agent, WebSocketTransport(socket))
    finally:
        if timeout:
            timeout.cancel()
            await asyncio.gather(timeout, return_exceptions=True)
        for sid in set(agent.pending) | set(agent.running) | set(agent.accepted):
            await agent.close_session(sid)


async def _serve(*, ready=None, stdio=False):
    from core.infrastructure.browser_capture import close_browser
    from core.infrastructure.http_client import aclose_all
    from core.runtime.monitoring import start_monitoring, stop_monitoring

    def check_path(socket, request):
        if request.path != ACP_PATH:
            return socket.respond(404, "Unknown WebSocket endpoint")
        if not endpoint.authorize(request.headers):
            response = socket.respond(401, "Unauthorized")
            response.headers["WWW-Authenticate"] = 'Bearer realm="acp"'
            return response
        return None

    async with AsyncExitStack() as cleanup:
        start_monitoring()
        cleanup.push_async_callback(stop_monitoring)
        cleanup.push_async_callback(aclose_all)
        cleanup.push_async_callback(close_browser)
        if stdio:
            await _handle()
            return
        endpoint = Endpoint.load(server=True, remote=current_config().HARNESS.remote)
        async with serve_websocket(
            _handle, endpoint.host, endpoint.port, ssl=endpoint.tls, max_size=LIMIT,
            compression=None, origins=[None], process_request=check_path, close_timeout=3,
        ) as server:
            port = server.sockets[0].getsockname()[1]
            logger.info("Harness ACP WSS listening on %s port %d at %s", endpoint.host, port, ACP_PATH)
            if ready:
                ready(port)
            await server.serve_forever()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stdio", action="store_true", help="Managed by the Agent plugin")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    if args.stdio:
        # ACP uses stdout.buffer (Windows) or stdout.fileno() (POSIX). Keep text logs off the wire.
        cast(Any, sys.stdout).write = sys.stderr.write
        config = RuntimeConfig.from_mapping(json.loads(os.environ.pop("HYPERBOT_WORKER_CONFIG")))
    else:
        config = RuntimeConfig.load()
        os.environ.setdefault("HYPERBOT_STATE_DIR", config.HARNESS.state_dir)
    asyncio.run(serve(config=config, stdio=args.stdio))


if __name__ == "__main__":
    main()
