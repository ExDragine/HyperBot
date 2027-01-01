# ruff: noqa: S101
import asyncio
import os
import subprocess
import sys
from contextvars import ContextVar
from dataclasses import FrozenInstanceError
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from core.bootstrap.services import host
from core.infrastructure.configs import RuntimeConfig, config_context, config_scope, current_config


def snapshot(name):
    return RuntimeConfig.from_mapping({"config_version": 2, "bot": {"name": name}})


def test_import_does_not_open_config_or_apply_dotenv(tmp_path):
    tmp_path = tmp_path / "empty"
    tmp_path.mkdir()
    (tmp_path / ".env").write_text("CONFIG_TEST_SENTINEL=unexpected", encoding="utf-8")
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[2]), HYPERBOT_CONFIG="missing.toml")
    env.pop("PYTHON_DOTENV_DISABLED", None)
    subprocess.run([sys.executable, "-c", """
import os
from core.infrastructure.configs import RuntimeConfig
from core.application.tasks.manager import TaskManager
from core.infrastructure.database.task_repository import SqlTaskRepository
assert "CONFIG_TEST_SENTINEL" not in os.environ
"""], check=True, cwd=tmp_path, env=env)
    assert list(tmp_path.iterdir()) == [tmp_path / ".env"]


def test_validation_and_nested_changes_leave_snapshot_intact():
    first = snapshot("one")
    with pytest.raises(FrozenInstanceError):
        first.BOT_NAME = "changed"
    first.AGENT_TOOL_BUDGETS["temporary"] = 1
    first.LLM_PROVIDERS["temporary"] = {}
    first.settings.providers.clear()
    assert "temporary" not in first.AGENT_TOOL_BUDGETS
    assert "temporary" not in first.LLM_PROVIDERS
    with pytest.raises(ValidationError):
        first.updated({"config_version": 2, "agent": {"runtime": "invalid"}})
    second = first.updated({"config_version": 2, "bot": {"name": "two"}})
    assert first.BOT_NAME == "one" and second.BOT_NAME == "two"
    assert first.REVISION != second.REVISION


@pytest.mark.asyncio
async def test_concurrent_drivers_and_background_connection_inherit_only_config():
    outer = current_config()
    grant = ContextVar("grant", default=None)

    async def observe():
        return current_config().BOT_NAME, grant.get()

    async def run(name):
        driver = SimpleNamespace()
        services = host(driver)
        services.config = snapshot(name)
        with config_scope(host(driver).configuration()) as config:
            grant.set(name)
            await asyncio.sleep(0)
            assert await observe() == (name, name)
            assert await asyncio.to_thread(current_config) is config
            assert await asyncio.create_task(observe(), context=config_context(config)) == (name, None)
            with pytest.raises(RuntimeError), config_scope(snapshot("inner")):
                raise RuntimeError
            assert current_config() is config
        assert current_config() is outer

    await asyncio.gather(run("one"), run("two"))


@pytest.mark.asyncio
async def test_engine_uses_its_own_settings_even_when_components_are_prepared_outside_a_turn(monkeypatch):
    from core.runtime import cognitive

    outer = current_config()
    monkeypatch.setattr(cognitive, "build_document_spec", lambda: {"name": current_config().BOT_NAME})
    engines = [cognitive.ChatEngine(config=snapshot(name)) for name in ("first", "second")]
    await asyncio.gather(*(engine._prepare_components() for engine in engines))
    assert [engine.document_subagent["name"] for engine in engines] == ["first", "second"]
    assert current_config() is outer
