# ruff: noqa: S101
"""Verify isolated imports and real NoneBot registration after component moves."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]


def _run(tmp_path, script):
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script], cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(_ROOT), "HYPERBOT_CONFIG": str(tmp_path / "env.toml")},
        capture_output=True, text=True, timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_message_components_import_without_registering_plugins(tmp_path):
    _run(tmp_path, """
import sys
from core.adapters.milky import attachments, gateway, message_normalizer, reply_context
import plugins.toolbox
assert 'plugins.agent.handlers' not in sys.modules
assert 'plugins.toolbox.settings' not in sys.modules
assert 'plugins.toolbox.update' not in sys.modules
import nonebot
try:
    nonebot.get_driver()
except ValueError:
    pass
else:
    raise AssertionError('Importing message components initialized NoneBot')
""")


def test_nonebot_registers_news_command(tmp_path):
    _run(tmp_path, """
import nonebot
nonebot.init(driver='nonebot.drivers.fastapi:Driver', log_level='WARNING')
assert nonebot.load_plugin('plugins.news') is not None
plugin = nonebot.get_plugin('news')
from plugins.news import commands
assert commands.news in plugin.matcher
assert nonebot.require('plugins.news') is plugin.module
""")


def test_nonebot_manages_local_harness_without_importing_it(tmp_path):
    _run(tmp_path, """
import asyncio
import os
import sys
from pathlib import Path
import nonebot

os.environ['HYPERBOT_DB_DIR'] = os.getcwd()
os.environ['HYPERBOT_LOGFIRE_ENABLED'] = 'false'
Path('mcp.json').write_text('{}')
nonebot.init(driver='nonebot.drivers.fastapi:Driver', log_level='WARNING')
assert nonebot.load_plugin('plugins.agent') is not None

from plugins.agent import handlers
async def check():
    await handlers.on_startup()
    try:
        assert handlers.worker.conn is not None
        process = handlers.worker.process
        assert process and process.returncode is None
        await handlers.worker.operation("model/info")
        assert not [m for m in sys.modules if m.startswith(('core.runtime', 'pydantic_ai_harness', 'core.bridge.worker', 'core.bridge.operations'))]
    finally:
        await handlers.on_shutdown()
    assert handlers.worker.conn is None and process.returncode is not None

asyncio.run(check())
""")


@pytest.mark.parametrize("first,second", [
    ("plugins.agent", "plugins.toolbox"),
    ("plugins.toolbox", "plugins.agent"),
])
def test_nonebot_registers_moved_commands_in_either_order(tmp_path, first, second):
    _run(tmp_path, f"""
import sys
import nonebot
nonebot.init(driver='nonebot.drivers.fastapi:Driver', log_level='WARNING')
assert nonebot.load_plugin({first!r}) is not None
assert nonebot.load_plugin({second!r}) is not None
from plugins.agent import handlers
from plugins.toolbox import menu, settings, update
agent = nonebot.get_plugin('agent')
toolbox = nonebot.get_plugin('toolbox')
assert handlers.common in agent.matcher
assert handlers.session_notice in agent.matcher
assert all(command in toolbox.matcher for command in (
    menu.vehelp_cmd, settings.model_cmd, settings.settings, update.updater, update.restart,
))
assert nonebot.require('plugins.agent') is agent.module
assert nonebot.require('plugins.toolbox') is toolbox.module
assert nonebot.get_plugin('acp') is None
assert not [m for m in sys.modules if m.startswith(('core.runtime', 'pydantic_ai_harness', 'core.bridge.worker', 'core.bridge.operations'))]
""")
