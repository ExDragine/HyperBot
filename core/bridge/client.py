"""One multiplexed ACP v2 connection, over managed stdio or remote WSS. Never replay a turn."""

import asyncio
import logging
import sys
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from pathlib import Path
from uuid import uuid4

import acp
from acp.experimental import v2
from acp.experimental.v2 import schema
from acp.transports import spawn_stdio_transport
from websockets.asyncio.client import connect

from core.concurrency import remaining_agent_time
from core.contracts import ProgressEvent
from core.contracts.qq import QqServices
from core.contracts.runtime import AgentRuntimeRequest, AgentRuntimeResult
from core.infrastructure.configs import RuntimeConfig, config_context, current_config
from core.infrastructure.paths import deployment_option, state_dir

from .endpoint import Endpoint, WebSocketTransport
from .platform import Turn
from .wire import LIMIT, META, decode_result, encode_request

logger = logging.getLogger(__name__)


class Host:
    def __init__(self):
        self.turns: dict[str, Turn] = {}
        self.completed: dict[str, asyncio.Future] = {}
        self.inserted: dict[str, str] = {}
        self.disconnected = False

    def revoke(self):
        self.disconnected = True
        for turn in self.turns.values():
            turn.revoke()
        self.turns.clear()
        for future in self.completed.values():
            if not future.done():
                future.set_result(None)

    async def session_update(self, session_id, update, **kwargs):
        turn = self.turns.get(session_id)
        future = self.completed.get(session_id)
        if not turn or not future or future.done():
            return
        if isinstance(update, schema.UserMessageUpdate):
            self.inserted[session_id] = update.message_id
        elif isinstance(update, schema.AgentMessageUpdate):
            if update.content is not None:
                turn.content[:] = update.content
        elif isinstance(update, schema.AgentMessageChunk):
            turn.content.append(update.content)
        elif isinstance(update, schema.SessionNotice) and turn.reporter:
            fields = (update.field_meta or {}).get(META)
            if fields:
                try:
                    await turn.reporter(ProgressEvent(
                        type=fields["type"], message=update.description or "", detail=fields.get("detail"),
                    ))
                except Exception as exc:
                    logger.warning("ACP notice handler failed (%s)", type(exc).__name__)
        elif isinstance(update, schema.IdleSessionStateUpdate):
            future.set_result(update)

    async def ext_method(self, method, params):
        turn = self.turns.get(params.get("sessionId"))
        if not turn:
            raise acp.RequestError.invalid_params()
        try:
            return await turn.handle(method, params)
        except Exception as exc:
            logger.warning("Rejected ACP callback (%s)", type(exc).__name__)
            raise acp.RequestError.invalid_params() from None


class _Connect(connect):
    def process_redirect(self, exc: Exception) -> Exception:
        # Never forward the client identity to a redirected endpoint.
        return exc


class Delivery:
    """Only the original connection may verify or settle this execution."""

    def __init__(self, conn, sid):
        self.conn, self.sid = conn, sid

    async def current(self) -> bool:
        async with asyncio.timeout(20):
            data = await self.conn.ext_method("qq/verify", {"sessionId": self.sid})
            return data.get("valid") is True

    async def delivered(self, sequences: set[str], success: bool) -> None:
        params = {"sessionId": self.sid, "sequences": sorted(sequences), "success": success}
        # An ACK response may have been lost. Only retry that exact ACK on this connection.
        for attempt in range(2):
            try:
                async with asyncio.timeout(5):
                    await self.conn.ext_method("qq/delivered", params)
                return
            except TimeoutError:
                if attempt:
                    raise

    async def close(self) -> None:
        with suppress(Exception):
            async with asyncio.timeout(3):
                await self.conn.close_session(session_id=self.sid)


class AcpClient:
    def __init__(self, endpoint: Endpoint | None = None):
        self.endpoint = endpoint
        self.lock = asyncio.Lock()
        self.stack = AsyncExitStack()
        self.conn = None
        self.host = Host()

        self.config: RuntimeConfig | None = None
        self.process: asyncio.subprocess.Process | None = None
        self.monitor: asyncio.Task | None = None
        self.closed = False
        self.attempted = False

    @property
    def local(self):
        return self.config is not None and self.config.HARNESS.mode == "local"

    async def start(self, config: RuntimeConfig):
        await self.close()
        self.config = config
        self.closed = self.attempted = False
        if self.local and config.HARNESS.auto_start:
            try:
                await self.connection()
            except Exception as exc:
                logger.error("Local Harness startup failed (%s). Other plugins remain available.", type(exc).__name__)

    def _watch(self, process, host):
        if not self.closed and (self.monitor is None or self.monitor.done()):
            self.monitor = asyncio.create_task(self._supervise(process, host), name="harness-supervisor",
                                               context=config_context(self.config or current_config()))

    async def _supervise(self, process, host):
        delay = 1
        while not self.closed:
            if process is not None:
                started = asyncio.get_running_loop().time()
                await process.wait()
                host.revoke()
                if asyncio.get_running_loop().time() - started > 60:
                    delay = 1
            if not self.config or not self.config.HARNESS.auto_restart:
                return
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)
            try:
                await self.connection()
            except Exception as exc:
                logger.warning("Harness restart failed (%s)", type(exc).__name__)
                process = None
            else:
                process, host = self.process, self.host

    async def _stdio(self, stack, config):
        storage = Path(config.HARNESS.state_dir).resolve()
        bot = state_dir().resolve()
        if storage.is_relative_to(bot) or bot.is_relative_to(storage):
            raise ValueError("Harness state must be separate from Bot attachments")
        env = {
            "PYTHONUTF8": "1", "PYTHON_DOTENV_DISABLED": "1",
            "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
            "HYPERBOT_STATE_DIR": str(storage),
            "HYPERBOT_WORKER_CONFIG": config.worker_config.get_secret_value(),
        }
        for key in ("PLAYWRIGHT_BROWSERS_PATH", "HYPERBOT_TOKENIZER_JSON", "HYPERBOT_LOGFIRE_ENABLED",
                    "LOGFIRE_TOKEN", "LOGFIRE_SERVICE_NAME", "LOGFIRE_SEND_TO_LOGFIRE",
                    "OPENAI_BASE_URL", "OPENAI_API_BASE", "DEEPSEEK_API_BASE", "HARNESS_BUDGET_DB",
                    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "SSL_CERT_FILE"):
            if value := deployment_option(key):
                env[key] = value
        return await stack.enter_async_context(spawn_stdio_transport(
            sys.executable, "-P", "-u", "-m", "core.bridge.worker", "--stdio",
            env=env, limit=LIMIT, shutdown_timeout=5,
        ))

    async def _connect(self):
        host = Host()
        config = self.config
        process = None
        timeout = config.HARNESS.startup_timeout_seconds if self.local and config else 15
        async with AsyncExitStack() as stack, asyncio.timeout(timeout):
            if self.local and config:
                reader, writer, process = await self._stdio(stack, config)
                connection = v2.connect_to_agent(host, writer, reader)
            else:
                endpoint = self.endpoint or Endpoint.load(remote=config.HARNESS.remote if config else None)
                socket = await stack.enter_async_context(_Connect(
                    endpoint.url, ssl=endpoint.tls, proxy=None, additional_headers=endpoint.headers,
                    max_size=LIMIT, compression=None, close_timeout=3,
                ))
                connection = v2.connect_to_agent(host, WebSocketTransport(socket, host.revoke))
            conn = await stack.enter_async_context(connection)
            response = await conn.initialize(
                protocol_version=v2.PROTOCOL_VERSION, info=schema.Implementation(name="hyperbot-qq", version="0.2.0"),
                capabilities=schema.ClientCapabilities(field_meta={META: True}),
            )
            caps = response.capabilities
            if not caps or (caps.field_meta or {}).get(META) is not True or not caps.session:
                raise RuntimeError("Incompatible Harness service")
            prompt = caps.session.prompt
            if not prompt or not (prompt.image and prompt.audio and prompt.embedded_context):
                raise RuntimeError("Incompatible Harness service")
            if self.closed:
                raise ConnectionError("Harness stopped during initialization")
            self.stack = stack.pop_all()
            self.host, self.conn, self.process = host, conn, process
            if process is not None:
                self._watch(process, host)

    async def connection(self):
        async with self.lock:
            if self.closed or (self.config and self.config.HARNESS.mode == "disabled"):
                raise ConnectionError("Harness disabled or stopped")
            if self.host.disconnected or self.conn is None or (self.process and self.process.returncode is not None):
                await self._stop()
                if self.local and self.attempted and self.config and not self.config.HARNESS.auto_restart:
                    raise ConnectionError("Local Harness restart disabled")
                self.attempted = True
                # Do not retain the first caller's QQ grants in the SDK receive loop.
                try:
                    await asyncio.create_task(self._connect(), context=config_context(self.config or current_config()))
                except asyncio.CancelledError:
                    # Cancellation before a handshake is not a failed worker or a replay.
                    self.attempted = False
                    raise
                except Exception:
                    if self.local:
                        self._watch(None, None)
                    raise
            return self.conn, self.host

    async def _stop(self):
        self.conn = self.process = None
        self.host.revoke()
        await self.stack.aclose()

    async def close(self):
        self.closed = True
        if self.monitor:
            self.monitor.cancel()
            await asyncio.gather(self.monitor, return_exceptions=True)
            self.monitor = None
        async with self.lock:
            await self._stop()

    @asynccontextmanager
    async def _channel(self):
        conn, host = await self.connection()
        try:
            yield conn, host
        except ConnectionError:
            # Invalidate only this connection, never replay.
            host.revoke()
            raise

    async def operation(self, method, **params):
        async with self._channel() as (conn, _):
            return await conn.ext_method(method, params)

    async def run(self, turn: Turn) -> AgentRuntimeResult:
        blocks, data = encode_request(turn.request)
        async with self._channel() as (conn, host):
            return await self._prompt(turn, blocks, data, conn, host)

    async def _prompt(self, turn, blocks, data, conn, host):
        async with asyncio.timeout(20):
            session = await conn.new_session(cwd="/", mcp_servers=[])
        sid = session.session_id
        host.turns[sid] = turn
        completed = host.completed[sid] = asyncio.get_running_loop().create_future()
        delivery = Delivery(conn, sid)
        retained = False
        try:
            accepted = await conn.prompt(
                session_id=sid, idempotency_key=uuid4().hex, prompt=blocks,
                **{META: {"request": data, "grant": turn.grant.model_dump(mode="json"),
                          "remaining": remaining_agent_time()}},
            )
            result = await completed
            if result is None:
                raise ConnectionError("Harness disconnected after prompt acceptance")
            if result.stop_reason == "cancelled":
                raise asyncio.CancelledError
            if result.stop_reason != "end_turn" or host.inserted.get(sid) != accepted.message_id:
                raise RuntimeError("Incomplete ACP turn")
            meta = (result.field_meta or {})[META]
            response = decode_result(turn.content, meta["result"])
            if turn.scope:
                turn.scope.low_weekly_quota = meta["low"] is True
                turn.scope.file_verifier = delivery
                turn.scope.delivery_hooks = delivery
                retained = True
            return response
        except asyncio.CancelledError:
            host.turns.pop(sid, None)
            turn.revoke()
            with suppress(Exception):
                async with asyncio.timeout(2):
                    await conn.cancel_session(session_id=sid)
            raise
        finally:
            host.completed.pop(sid, None)
            host.inserted.pop(sid, None)
            host.turns.pop(sid, None)
            turn.revoke()
            if not retained:
                await delivery.close()


worker = AcpClient()
worker.closed = True


class AcpRuntime:
    def __init__(self, services: QqServices | None = None, *, client: AcpClient = worker):
        self.services = services
        self.client = client

    async def prompt(self, request: AgentRuntimeRequest, /, *, progress_reporter=None) -> AgentRuntimeResult:
        turn = Turn(request, self.services, progress_reporter)
        return await self.client.run(turn)


class AcpDecisionProvider:
    async def decide(self, state, questions):
        from core.decision.models import DecisionResult

        return DecisionResult(**await worker.operation("model/decision", state=state, questions=questions))


async def assistant_agent(system_prompt: str, user_prompt: str, *, tools=None):
    if tools:
        raise ValueError("Auxiliary calls cannot transfer executable tools")
    return (await worker.operation("model/assistant", system=system_prompt, prompt=user_prompt))["text"]


async def propose_event_action(event, rule, actions):
    result = await worker.operation(
        "model/event", event=event.model_dump(mode="json"), rule=rule.model_dump(mode="json"), actions=list(actions),
    )
    return result["action"]


async def clear_group_memory(bot, group):
    await worker.operation("qq/clear_group_memory", bot=str(bot), group=str(group))
