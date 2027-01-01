# ruff: noqa: S101
"""Exercise actual SDK stdio lifecycle without platform accounts or model traffic."""
import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from core.bridge.client import AcpClient
from core.infrastructure.configs import RuntimeConfig


def settings(**options):
    return RuntimeConfig.from_mapping({
        "config_version": 2, "bot": {"name": "Fixture"},
        "models": {"advanced_model": "offline"},
        "key": {"github_pat": "host-only"},
        "agent_policy": {"whitelist_group_list": [123]},
        "harness": options,
    })


async def test_disabled_never_spawns_or_connects(monkeypatch):
    client = AcpClient()
    connect = AsyncMock()
    monkeypatch.setattr(client, "_connect", connect)
    await client.start(settings(mode="disabled"))
    with pytest.raises(ConnectionError):
        await client.operation("model/info")
    connect.assert_not_called()
    await client.close()


async def test_local_process_restart_revokes_outstanding_turns(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HYPERBOT_STATE_DIR", "state/bot")
    monkeypatch.setenv("SUPERUSERS", "host-only")
    monkeypatch.setenv("HYPERBOT_LOGFIRE_ENABLED", "false")
    config = settings()
    raw = config.worker_config.get_secret_value()
    assert "host-only" not in raw and "agent_policy" not in json.loads(raw)
    client = AcpClient()
    await client.start(config)
    try:
        proc, host = client.process, client.host
        assert proc and proc.returncode is None
        outstanding = host.completed["accepted"] = asyncio.get_running_loop().create_future()
        proc.kill()
        async with asyncio.timeout(60):
            assert await outstanding is None
            assert host.disconnected
            while client.process in (proc, None):
                await asyncio.sleep(0.1)
        replacement = client.process
        assert client.host is not host and not client.host.completed
        assert (await client.operation("model/info"))["advanced"] == "offline"
    finally:
        await client.close()
    assert replacement.returncode is not None and client.monitor is None
    with pytest.raises(ConnectionError):
        await client.connection()


async def test_lazy_start_concurrency_and_no_restart(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HYPERBOT_STATE_DIR", "state/bot")
    monkeypatch.setenv("HYPERBOT_LOGFIRE_ENABLED", "false")
    client = AcpClient()
    await client.start(settings(auto_start=False, auto_restart=False))
    try:
        assert client.process is None
        channels = await asyncio.gather(*(client.connection() for _ in range(3)))
        assert all(conn is client.conn for conn, _ in channels)
        proc = client.process
        proc.kill()
        await asyncio.wait_for(proc.wait(), 8)
        with pytest.raises(ConnectionError, match="restart disabled"):
            await client.connection()
    finally:
        await client.close()


async def test_cancelling_lazy_start_does_not_disable_next_request(monkeypatch):
    client = AcpClient()
    await client.start(settings(auto_start=False, auto_restart=False))
    connect = AsyncMock(side_effect=[asyncio.CancelledError(), RuntimeError("second handshake")])
    monkeypatch.setattr(client, "_connect", connect)
    try:
        with pytest.raises(asyncio.CancelledError):
            await client.connection()
        with pytest.raises(RuntimeError, match="second handshake"):
            await client.connection()
    finally:
        await client.close()


async def test_nested_state_is_rejected_before_spawn(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HYPERBOT_STATE_DIR", "state")
    client = AcpClient()
    await client.start(settings(auto_start=False, auto_restart=False))
    try:
        with pytest.raises(ValueError, match="separate"):
            await client.connection()
    finally:
        await client.close()
