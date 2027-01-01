"""Connection configuration local to each installation. ACP is the only wire protocol."""

import json
import os
import re
import secrets
import ssl
from dataclasses import dataclass, field

from acp import RequestError
from websockets.exceptions import ConnectionClosed

ACP_PATH = "/acp"


@dataclass(frozen=True)
class Endpoint:
    host: str
    port: int
    token: str = field(repr=False)
    tls: ssl.SSLContext = field(repr=False)

    @property
    def url(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"wss://{host}:{self.port}{ACP_PATH}"

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"} if self.token else {}

    def authorize(self, headers) -> bool:
        if not self.token:
            return True
        values = headers.get_all("Authorization")
        if len(values) != 1:
            return False
        scheme, _, token = values[0].partition(" ")
        return scheme.lower() == "bearer" and token.isascii() and secrets.compare_digest(self.token, token)

    @classmethod
    def load(cls, *, server: bool = False, remote=None):
        options = {}
        if remote is not None:
            options.update(ACP_HOST=remote.host, ACP_PORT=str(remote.port), ACP_TLS_CA=remote.ca,
                           ACP_TLS_CERT=remote.cert, ACP_TLS_KEY=remote.key, ACP_TOKEN=remote.token.get_secret_value())
        options.update(os.environ)
        host = options.get("ACP_HOST") or "127.0.0.1"
        port = int(options.get("ACP_PORT") or "8765")
        ca, cert, key = (options.get(f"ACP_TLS_{name}") for name in ("CA", "CERT", "KEY"))
        if not (ca and cert and key):
            raise ValueError("WSS requires mutual TLS: ACP_TLS_CA, ACP_TLS_CERT and ACP_TLS_KEY")
        if any(char in host for char in "/?#@[]") or not 0 <= port <= 65535:
            raise ValueError("Invalid ACP host or port")
        token = options.get("ACP_TOKEN") or ""
        if token and (len(token) < 32 or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token)):
            raise ValueError("Optional ACP_TOKEN must have at least 32 RFC 6750 bearer characters")
        purpose = ssl.Purpose.CLIENT_AUTH if server else ssl.Purpose.SERVER_AUTH
        tls = ssl.create_default_context(purpose, cafile=ca)
        tls.load_cert_chain(cert, key)
        tls.verify_mode = ssl.CERT_REQUIRED
        return cls(host, port, token, tls)


class WebSocketTransport:
    """ACP message transport over an already authenticated WebSocket.

    The SDK's public URL factory cannot configure client certificates. Leave
    RPC dispatch, request IDs, cancellation and v2 validation to the SDK.
    """

    def __init__(self, socket, on_disconnect=None):
        self.socket = socket
        self.on_disconnect = on_disconnect

    async def send(self, message):
        try:
            await self.socket.send(json.dumps(message, ensure_ascii=False, allow_nan=False, separators=(",", ":")))
        except ConnectionClosed as exc:
            raise ConnectionError("ACP WebSocket closed") from exc

    async def receive(self):
        try:
            return await self._receive()
        except ConnectionClosed:
            if self.on_disconnect:
                self.on_disconnect()
            return None
        except BaseException:
            if self.on_disconnect:
                self.on_disconnect()
            raise

    async def _receive(self):
        while True:
            frame = await self.socket.recv()
            if not isinstance(frame, str):
                continue
            try:
                message = json.loads(frame)
            except ValueError:
                error = RequestError.parse_error()
            else:
                if isinstance(message, dict) and message:
                    return message
                error = RequestError.invalid_request()
            await self.send({"jsonrpc": "2.0", "id": None, "error": error.to_error_obj()})

    async def close(self):
        await self.socket.close()
