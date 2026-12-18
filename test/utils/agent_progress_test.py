# ruff: noqa: S101
import asyncio

import pytest

from utils.agents.progress import ProgressEvent, emit_progress


@pytest.mark.asyncio
async def test_reporter_failure_does_not_leak_payload_or_interrupt_turn(caplog):
    async def reporter(event):
        raise RuntimeError("private message")

    await emit_progress(reporter, ProgressEvent("thinking", "private question"))
    assert "RuntimeError" in caplog.text
    assert "private" not in caplog.text


@pytest.mark.asyncio
async def test_progress_cancellation_propagates():
    async def reporter(event):
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await emit_progress(reporter, ProgressEvent("thinking", "thinking"))
