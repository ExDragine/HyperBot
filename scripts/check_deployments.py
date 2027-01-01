"""Offline acceptance test for two exported projects in different interpreters and working directories."""

import asyncio
import os
import shutil
import sys
import tempfile
from pathlib import Path

from export_project import ROOT, export
from init_acp_tls import issue

SERVICE = r"""
import asyncio, sys, os
from pathlib import Path
from importlib.util import find_spec
assert not any(find_spec(name) for name in ['nonebot', 'plugins', 'core.bridge.client', 'sqlmodel'])
from core.bridge.worker import serve
from core.runtime import cognitive, harness_controls
from core.runtime.monitoring import start_monitoring
from pydantic_ai.messages import ToolReturnPart
from scripted_model import answer, scripted_model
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

async def main():
    service = asyncio.create_task(serve(ready=lambda port: print("READY", port, flush=True)))
    stop = asyncio.create_task(asyncio.to_thread(sys.stdin.buffer.read, 1))
    done, _ = await asyncio.wait((service, stop), return_when=asyncio.FIRST_COMPLETED)
    if service in done:
        await service
    service.cancel()
    await asyncio.gather(service, return_exceptions=True)
    assert not Path("state/hyperbot.db").exists() and not Path("hyperbot.db").exists()
    assert Path("state/budget.db").is_file()
    assert not Path("state/sandbox/memory/dm-42/images/test.png").exists()
asyncio.run(main())
"""

BOT = r"""
import asyncio, os
from pathlib import Path
from importlib.util import find_spec
assert not any(find_spec(name) for name in ['pydantic_ai', 'pydantic_ai_harness', 'core.runtime', 'core.bridge.worker'])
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
    assert not handlers.worker.conn
    assert Path("state/hyperbot.db").is_file() and not Path("hyperbot.db").exists()
    try:
        info = await handlers.worker.operation("model/info")
        assert info["advanced"] == "offline-harness", info
        source = Path("state/sandbox/memory/dm-42/images/test.png")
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
        assert not Path("state/budget.db").exists()
    finally:
        await handlers.on_shutdown()
asyncio.run(check())
"""


def interpreter(role):
    python = ROOT / "projects" / role / ".venv" / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    if not python.is_file():
        raise FileNotFoundError(f"Run uv sync --locked --project projects/{role}")
    return python


async def check(root: Path):
    env = {k: v for k, v in os.environ.items() if k in {
        "SystemRoot", "SYSTEMROOT", "PATH", "TEMP", "TMP", "USERPROFILE", "HOME", "LANG", "APPDATA", "LOCALAPPDATA",
    }}
    env.update(PYTHONUTF8="1", HYPERBOT_LOGFIRE_ENABLED="false", ACP_PORT="0")
    issue(root / "certs", "127.0.0.1")
    for role in ("bot", "harness"):
        project = root / role
        export(role, project)
        shutil.copytree(root / "certs" / role, project / "certs")
        shutil.copy2(project / "acp.env.example", project / "acp.env")
        shutil.copy2(project / ".env.example", project / ".env")
        config = (project / "env.toml.example").read_text(encoding="utf8")
        if role == "harness":
            config = config.replace('advanced_model = ""', 'advanced_model = "offline-harness"')
            (project / "mcp.json").write_text("{}", encoding="utf8")
            shutil.copy2(ROOT / "test/integration/scripted_model.py", project)
        (project / "env.toml").write_text(config, encoding="utf8")
    service = await asyncio.create_subprocess_exec(
        interpreter("harness"), "-s", "-u", "-c", SERVICE, cwd=root / "harness", env=env,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(90):
            while line := await service.stdout.readline():
                if line.startswith(b"READY "):
                    env["ACP_PORT"] = line.split()[1].decode()
                    break
            else:
                raise RuntimeError("Service failed to start")
        bot = await asyncio.create_subprocess_exec(
            interpreter("bot"), "-s", "-u", "-c", BOT, cwd=root / "bot", env=env,
        )
        if await asyncio.wait_for(bot.wait(), 120):
            raise RuntimeError("Bot acceptance check failed")
    finally:
        service.stdin.close()
        if await asyncio.wait_for(service.wait(), 30):
            raise RuntimeError("Service acceptance check failed")
    print("Independent deployments passed.")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        asyncio.run(check(Path(directory)))
