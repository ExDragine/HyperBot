# ruff: noqa: S101
"""Package entries stay inert on plain import and register under the NoneBot loader."""

import os
import subprocess  # noqa: S404
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]


def _run(tmp_path, script):
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script], cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(_ROOT), "HYPERBOT_CONFIG": str(tmp_path / "env.toml")},
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_package_entries_register_nothing_on_plain_import(tmp_path):
    _run(tmp_path, """
import importlib.util
import sys

from core.adapters.milky import attachments, gateway, message_normalizer, reply_context
import plugins.clockwork
import plugins.playground
import plugins.wolfx
import plugins.events

assert importlib.util.find_spec('plugins.dashboard') is None
assert 'plugins.agent.handlers' not in sys.modules
assert 'plugins.playground.commands' not in sys.modules
assert 'plugins.clockwork.runtime' not in sys.modules
assert 'plugins.events.runtime' not in sys.modules
assert not hasattr(plugins.playground, 'paint_entry')
assert not hasattr(plugins.playground, 'notice')
assert not hasattr(plugins.clockwork, 'task_manager')
assert not hasattr(plugins.clockwork, 'engine')
assert not hasattr(plugins.wolfx, 'start_wolfx_service')

import nonebot
try:
    nonebot.get_driver()
except ValueError:
    pass
else:
    raise AssertionError('Importing plugin packages initialized NoneBot')
""")


@pytest.mark.parametrize("plugin", ["playground", "wolfx", "clockwork", "events"])
def test_nonebot_loader_registers_each_package_entry(tmp_path, plugin):
    _run(tmp_path, f"""
import os
import pathlib

# The entries read overrides() while registering, so give them a v2 file.
pathlib.Path(os.environ['HYPERBOT_CONFIG']).write_text('config_version = 2\\n', encoding='utf-8')

import nonebot
nonebot.init(driver='nonebot.drivers.fastapi:Driver', log_level='WARNING')
from unittest.mock import patch
driver = nonebot.get_driver()
with patch.object(driver, 'on_shutdown', wraps=driver.on_shutdown) as register:
    assert nonebot.load_plugin('plugins.{plugin}') is not None

if {plugin!r} == 'playground':
    from plugins.playground import commands
    registered = nonebot.get_plugin('playground').matcher
    assert commands.paint_entry in registered
    assert commands.notice in registered
elif {plugin!r} == 'wolfx':
    from plugins.wolfx import start_wolfx_service, stop_wolfx_service
    assert callable(start_wolfx_service) and callable(stop_wolfx_service)
elif {plugin!r} == 'events':
    from plugins.events import runtime
    registered = nonebot.get_plugin('events').matcher
    assert runtime.requests in registered and runtime.command in registered
    assert runtime.requests.type == 'request'
else:
    from plugins.clockwork import runtime
    from core.bootstrap import services
    assert services.host().tasks is None
    assert callable(runtime.init_task_system)
    from core.infrastructure.http_client import aclose_all
    assert sum(call.args == (aclose_all,) for call in register.call_args_list) == 1
""")


def test_all_local_plugins_share_one_host_without_dashboard_routes(tmp_path):
    (tmp_path / "env.toml").write_text(
        'config_version = 2\n[dashboard]\npassword = "unused"\n', encoding="utf-8",
    )
    _run(tmp_path, """
import asyncio
from pathlib import Path

import nonebot
import plugins

nonebot.init(driver="nonebot.drivers.fastapi:Driver", log_level="WARNING")
for entry in sorted(Path(next(iter(plugins.__path__))).glob("*/__init__.py")):
    assert nonebot.load_plugin("plugins." + entry.parent.name) is not None, entry

from plugins.clockwork import runtime
from core.bootstrap import services
from core.application.qq.qq_services import default_qq_services

assert services.host().tasks is None
assert nonebot.get_plugin("dashboard") is None
assert all(not route.path.startswith(("/dashboard", "/api/dashboard")) for route in nonebot.get_app().routes)

async def startup():
    await runtime.init_task_system()
    assert default_qq_services().task_manager() is services.task_manager()
    job = await services.task_manager().get_task("daily_news")
    assert job.handler_module == "core.adapters.news.scheduler"

asyncio.run(startup())
""")
