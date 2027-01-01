# ruff: noqa: S101
"""A Harness tool failure must log useful diagnostics once without resending."""

import subprocess
import sys
from pathlib import Path


def test_real_milky_failure_logs_once_without_retry(tmp_path):
    script = r'''
import asyncio
import logging
import sys
sys.path.insert(0, sys.argv[1])
from test.integration.scripted_model import answer, scripted_model, exercise
from core.capabilities.tool_registry import tool
from core.runtime.tool_errors import ToolExecutionUncertainError
from nonebot.adapters.milky.exception import ActionFailed
records, calls = [], []
class Capture(logging.Handler):
    def emit(self, record):
        records.append(record)
for name in ("core.runtime.tool_errors", "core.runtime.progress"):
    logger = logging.getLogger(name)
    logger.setLevel(logging.WARNING)
    logger.addHandler(Capture())

@tool
async def send_plain_text(text: str) -> str:
    """Send a synthetic QQ message."""
    calls.append(text)
    raise ActionFailed(status="failed", retcode=1200,
                       message="消息过长: " + text + " token=private-token",
                       data={"user_id": 123456789, "secret": "private-data"})

async def main():
    model = scripted_model(responses=[
        answer(content="", tool_calls=[{
            "name": "send_plain_text", "args": {"text": "private outgoing body"}, "id": "send-1",
        }]),
        answer(content="must not continue"),
    ])
    try:
        await exercise(model, [send_plain_text])
    except ToolExecutionUncertainError as exc:
        assert str(exc) == "send_plain_text"
    else:
        raise AssertionError("mutating tool failure must stop the turn")
    assert calls == ["private outgoing body"]
    failures = [r.getMessage() for r in records if r.name == "core.runtime.tool_errors"]
    assert len(failures) == 1 and "milky_retcode=1200" in failures[0] and "消息过长" in failures[0]
    warnings = [r.getMessage() for r in records if r.name == "core.runtime.progress"]
    assert not warnings
    for value in ("private outgoing body", "private-token", "private-data", "123456789"):
        assert value not in "\n".join(failures + warnings)

asyncio.run(main())
'''
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script, str(Path(__file__).resolve().parents[2])],
        cwd=tmp_path, capture_output=True, text=True, timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr
