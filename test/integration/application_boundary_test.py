# ruff: noqa: S101, S404
"""Exercise the application without a bot host, database, model runtime or configuration."""

import os
import subprocess
import sys
from pathlib import Path


def test_application_requires_only_its_ports(tmp_path):
    script = r"""
import asyncio
import importlib
import pkgutil
import sys
from decimal import Decimal
from unittest.mock import AsyncMock

sys.path.insert(0, sys.argv[1])
forbidden = (
    "nonebot", "nonebot_plugin_alconna", "plugins", "sqlmodel", "sqlalchemy", "apscheduler",
    "pydantic_ai", "pydantic_ai_harness", "core.infrastructure", "core.bootstrap",
    "core.adapters", "core.runtime", "core.providers", "core.capabilities", "tools",
)


class RejectFrameworks:
    def find_spec(self, fullname, path, target=None):
        if any(fullname == name or fullname.startswith(name + ".") for name in forbidden):
            raise AssertionError(f"Application loaded {fullname}")


sys.meta_path.insert(0, RejectFrameworks())
from core import application, contracts

for package in (application, contracts):
    loaded = {m.name for m in pkgutil.walk_packages(package.__path__, package.__name__ + ".")}
    assert loaded
    for module in sorted(loaded):
        importlib.import_module(module)

from core.application.qq.quota import claim_weekly_warning, weekly_quota_text
from core.application.qq.scheduled_job import run_scheduled_prompt
from core.application.qq.qq_turn import current_turn
from core.application.tasks.task_execution import TaskExecutor
from core.contracts.quota import WarningReservation
from core.contracts.runtime import AgentRuntimeResult
from core.contracts.tasks import ScheduledJob, TaskClaim, TaskRunResult

job = ScheduledJob("42", "group", "456", "news", "final", False)
claim = TaskClaim("job", "ticket", "unimportable", "execute", True, job, "7")


class Store:
    async def claim_execution(self, job_id, timeout):
        assert job_id == "job" and timeout == 10
        return claim

    log_execution = AsyncMock(return_value="unknown")


class Runtime:
    async def prompt(self, request, **kwargs):
        scope = current_turn("42", 456)
        assert scope.bot_id == "7" and not scope.permits("platform")
        assert request.job_prompt == "scheduled-task" and request.prompt == "news"
        return AgentRuntimeResult("done")


async def dispatch(item):
    assert item is claim
    result = await run_scheduled_prompt(Runtime(), item.job_id, item.bot_user_id, item.metadata)
    return TaskRunResult(output_summary=result.text)


async def main():
    store = Store()
    handler = AsyncMock(side_effect=dispatch)
    result = await TaskExecutor(store, handler, lambda: 10).execute("job")
    assert result.status == "unknown" and result.output_summary == "done"
    handler.assert_awaited_once_with(claim)
    assert current_turn("42", 456) is None
    assert store.log_execution.await_count == 1
    assert store.log_execution.await_args.kwargs["claim_token"] == "ticket"

    release = AsyncMock()
    account = AsyncMock()
    account.remaining.return_value = Decimal("0.05")
    account.claim_warning.return_value = WarningReservation(Decimal("0.05"), Decimal("1"), release)

    def quota(sender, limit):
        assert (sender, limit) == ("42", 1)
        return account

    assert "5%" in await weekly_quota_text("42", 1, quota)
    warning, cancel = await claim_weekly_warning("42", 1, quota)
    assert "5%" in warning
    release.assert_not_awaited()
    await cancel()
    release.assert_awaited_once()
    assert await claim_weekly_warning("42", 0, quota) is None


asyncio.run(main())
"""
    root = Path(__file__).resolve().parents[2]
    work = tmp_path / "without-config"
    work.mkdir()
    env = {key: value for key, value in os.environ.items() if not key.startswith("HYPERBOT_")}
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-I", "-c", script, str(root)],
        cwd=work, env=env, capture_output=True, timeout=25,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert not list(work.iterdir())
