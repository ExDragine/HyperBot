"""Process control belongs to the test fixture, never to NoneBot."""

import asyncio
import os
import secrets
import sys
from pathlib import Path
from uuid import uuid4

from core.bridge.client import AcpClient
from core.bridge.endpoint import Endpoint
from scripts.init_acp_tls import issue

_DRIVER = """
import asyncio, sys
from core.bridge.worker import serve

async def main():
    service = asyncio.create_task(serve(ready=lambda port: print('READY', port, flush=True)))
    stop = asyncio.create_task(asyncio.to_thread(sys.stdin.buffer.read, 1))
    done, _ = await asyncio.wait((service, stop), return_when=asyncio.FIRST_COMPLETED)
    if service in done:
        await service
    service.cancel()
    await asyncio.gather(service, return_exceptions=True)

asyncio.run(main())
"""


class HarnessServer:
    def __init__(self, script="", *, cwd=None):
        self.script = script
        self.cwd = cwd or Path.cwd()
        self.token = secrets.token_hex(32)
        self.certs = self.cwd / f"certs-{uuid4().hex}"
        issue(self.certs, "127.0.0.1")
        self.client = AcpClient()
        self.process = None

    async def start(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("ACP_")}
        env.update(
            ACP_HOST="127.0.0.1", ACP_PORT=str(self.client.endpoint.port if self.client.endpoint else 0),
            ACP_TLS_CA=str(self.certs / "harness/ca.pem"),
            ACP_TLS_CERT=str(self.certs / "harness/harness.pem"),
            ACP_TLS_KEY=str(self.certs / "harness/harness.key"),
            ACP_TOKEN=self.token, HYPERBOT_LOGFIRE_ENABLED="false", PYTHONUTF8="1",
            HYPERBOT_CONFIG=str(self.cwd / "env.toml"), PYTHONPATH=str(Path(__file__).resolve().parents[2]),
        )
        self.process = await asyncio.create_subprocess_exec(
            sys.executable, "-u", "-c", self.script + "\n" + _DRIVER, env=env, cwd=self.cwd,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        )
        try:
            async with asyncio.timeout(45):
                while line := await self.process.stdout.readline():
                    if line.startswith(b"READY "):
                        import ssl

                        tls = ssl.create_default_context(cafile=self.certs / "bot/ca.pem")
                        tls.load_cert_chain(self.certs / "bot/bot.pem", self.certs / "bot/bot.key")
                        self.client.endpoint = Endpoint("127.0.0.1", int(line.split()[1]), self.token, tls)
                        return self.client
                raise RuntimeError("Harness exited before listening")
        except BaseException:
            await self.close()
            raise

    async def close(self):
        await self.client.close()
        if self.process and self.process.returncode is None:
            self.process.stdin.close()
            await asyncio.wait_for(self.process.wait(), 15)
