"""Offline acceptance for one project running managed stdio or remote mTLS WSS."""

import asyncio
import os
import shutil
import sys
import tempfile
from pathlib import Path

from init_acp_tls import issue

ROOT = Path(__file__).resolve().parents[1]

FIXTURE = r"""
import asyncio, sys, os
from pathlib import Path

from core.bridge.worker import serve
from core.runtime import cognitive, harness_controls
from core.runtime.monitoring import start_monitoring
from pydantic_ai.messages import ToolReturnPart
from test.integration.scripted_model import answer, scripted_model
from unittest.mock import AsyncMock

cognitive.detect_browser_capture_intent = AsyncMock(return_value=set())
def approve_fixture(messages, info):
    tool = info.output_tools[0]
    field = next(iter(tool.parameters_json_schema["properties"]))
    return answer(tool_calls=[dict(name=tool.name, id="judge", args={field:"no"})])
harness_controls.decision_model = lambda: scripted_model([approve_fixture, approve_fixture])

def model(**kwargs):
    def check(messages, info):
        returns = [p for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
        assert any("100%" in str(p.content) for p in returns), returns
        return answer("confirmed")
    return scripted_model([
        answer(tool_calls=[dict(name="get_weekly_quota", id="quota", args={})]),
        answer(tool_calls=[dict(name="send_image", id="image", args={"source": "/memory/dm-42/images/test.png"})]),
        answer(tool_calls=[dict(name="send_file", id="file", args={"path_or_url": "/memory/dm-42/images/test.png"})]),
        check,
    ])
cognitive.create_agent_model = model

assert not any(n in sys.modules for n in ("nonebot", "plugins.agent", "core.bridge.client"))
"""

SERVICE = FIXTURE + r"""
async def main():
    service = asyncio.create_task(serve(ready=lambda port: print("READY", port, flush=True)))
    stop = asyncio.create_task(asyncio.to_thread(sys.stdin.buffer.read, 1))
    done, _ = await asyncio.wait((service, stop), return_when=asyncio.FIRST_COMPLETED)
    if service in done:
        await service
    service.cancel()
    await asyncio.gather(service, return_exceptions=True)
    assert not Path("state/harness/hyperbot.db").exists() and not Path("hyperbot.db").exists()
    assert Path("state/harness/budget.db").is_file()
    assert not Path("state/harness/sandbox/memory/dm-42/images/test.png").exists()
asyncio.run(main())
"""

BOT = r"""
import asyncio, os
from pathlib import Path
import os,sys
from core.bridge import client
local = os.getenv("CHECK_LOCAL") == "1"
if local:
    spawn = client.spawn_stdio_transport
    def offline(python, *args, **kwargs):
        assert "MILKY_CLIENTS" not in kwargs["env"] and "SUPERUSERS" not in kwargs["env"]
        return spawn(python, "-P", "-u", "-c", os.environ["CHECK_SCRIPT"], "--stdio", **kwargs)
    client.spawn_stdio_transport = offline
import nonebot
nonebot.init(driver='nonebot.drivers.fastapi:Driver', log_level="WARNING")
for name in ("agent", "clockwork", "news", "toolbox", "events", "wolfx", "playground"):
    assert nonebot.load_plugin("plugins."+name), name
from plugins.agent import handlers
from core.application.qq.private_turn import PrivateChatRun
from core.application.qq.qq_turn import bind_turn
from core.contracts import ConversationRef, Participant
from core.contracts.runtime import AgentRuntimeRequest

async def check():
    await handlers.on_startup()
    assert bool(handlers.worker.conn) == local
    assert not any(n in sys.modules for n in ("core.runtime", "core.bridge.worker", "pydantic_ai_harness"))
    assert Path("state/bot/hyperbot.db").is_file() and not Path("hyperbot.db").exists()
    try:
        info = await handlers.worker.operation("model/info")
        assert info["advanced"] == "offline-harness", info
        source = Path("state/bot/sandbox/memory/dm-42/images/test.png")
        source.parent.mkdir(parents=True, exist_ok=True)
        raw = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 512
        source.write_bytes(raw)
        uploads = []

        class OfflineMilky:
            self_id = "7"

            async def upload_private_file(self, *, user_id, path, file_name):
                assert str(user_id) == "42" and file_name == "test.png"
                assert Path(path) != source.resolve() and Path(path).read_bytes() == raw
                uploads.append(Path(path))
                return "receipt"

        handlers.milky_services.get_bot = lambda account: OfflineMilky()
        scope = PrivateChatRun("42", input_text="quota")
        scope.attachment_paths.add("/memory/dm-42/images/test.png")
        request = AgentRuntimeRequest(
            user_id="42", prompt="quota", workspace_key="dm-42", principal=Participant("42", "test"),
            conversation=ConversationRef("qq", "7", "private", "42"), capabilities=frozenset({"platform:qq", "qq:tools"}),
        )
        with bind_turn(scope):
            result = await handlers.prompt_runtime.prompt(request)
        assert result.status == "success" and result.text == "confirmed", result
        assert len(result.artifacts) == 1 and result.artifacts[0].data == raw and not result.artifacts[0].path
        assert len(uploads) == 1 and not uploads[0].exists(), uploads
        assert await scope.file_verifier.current()
        await scope.delivery_hooks.delivered({"1"}, True)
        await scope.delivery_hooks.close()
        assert not Path("state/bot/budget.db").exists()
        assert Path("state/harness/budget.db").exists()
        assert not Path("state/harness/sandbox/memory/dm-42/images/test.png").exists()
    finally:
        await handlers.on_shutdown()
asyncio.run(check())
"""


async def check(root: Path, local: bool):
    env = {k: v for k, v in os.environ.items() if k.upper() in {
        "SYSTEMROOT", "PATH", "TEMP", "TMP", "USERPROFILE", "HOME", "LANG", "APPDATA", "LOCALAPPDATA",
    }}
    env.update(PYTHONUTF8="1", HYPERBOT_LOGFIRE_ENABLED="false", PYTHONPATH=str(ROOT),
               CHECK_LOCAL=str(int(local)), NICKNAME='["Test"]')
    root.mkdir()
    config = (ROOT / "env.toml.example").read_text(encoding="utf8").replace('advanced_model = ""', 'advanced_model = "offline-harness"')
    if not local:
        config = config.replace('mode = "local"', 'mode = "remote"')
    (root / "env.toml").write_text(config, encoding="utf8")
    (root / "mcp.json").write_text("{}", encoding="utf8")
    shutil.copy2(ROOT / ".env.example", root / ".env")
    service = None
    try:
        if local:
            env["CHECK_SCRIPT"] = FIXTURE + "\nfrom core.bridge.worker import main; main()"
        else:
            issue(root / "certs", "127.0.0.1")
            env.update(ACP_PORT="0", ACP_TLS_CA="certs/harness/ca.pem", ACP_TLS_CERT="certs/harness/harness.pem",
                       ACP_TLS_KEY="certs/harness/harness.key", HYPERBOT_STATE_DIR="state/harness")
            service = await asyncio.create_subprocess_exec(
                sys.executable, "-s", "-u", "-c", SERVICE, cwd=root, env=env,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            )
            async with asyncio.timeout(90):
                while line := await service.stdout.readline():
                    if line.startswith(b"READY "):
                        env["ACP_PORT"] = line.split()[1].decode()
                        break
                else:
                    raise RuntimeError("Service failed to start")
            # Exercise the Bot's TOML configuration independently of server overrides.
            config = config.replace("port = 8765", f"port = {env['ACP_PORT']}", 1)
            for field, filename in (("ca", "ca.pem"), ("cert", "bot.pem"), ("key", "bot.key")):
                config = config.replace(f'{field} = ""', f'{field} = "certs/bot/{filename}"', 1)
            (root / "env.toml").write_text(config, encoding="utf8")
            env = {key: value for key, value in env.items() if not key.startswith("ACP_")}
            env["HYPERBOT_STATE_DIR"] = "state/bot"
        bot = await asyncio.create_subprocess_exec(sys.executable, "-s", "-u", "-c", BOT, cwd=root, env=env)
        try:
            if await asyncio.wait_for(bot.wait(), 120):
                raise RuntimeError("Bot acceptance check failed")
        finally:
            if bot.returncode is None:
                bot.kill()
                await bot.wait()
    finally:
        if service:
            service.stdin.close()
            if await asyncio.wait_for(service.wait(), 30):
                raise RuntimeError("Service acceptance check failed")
    print(f"{root.name} passed.")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        for mode in ("stdio", "wss"):
            asyncio.run(check(Path(directory) / mode, mode == "stdio"))
