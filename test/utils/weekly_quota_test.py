# ruff: noqa: S101
import asyncio
from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import Mock

import pytest
from pydantic_ai_harness.spend_limits import SpendEntry

from core.adapters.milky import quota as quota_module
from core.infrastructure import spend
from core.infrastructure.weekly_budget import WeeklyBudget
from core.timeutil import SHANGHAI


@pytest.mark.asyncio
async def test_warning_is_atomic_per_sender_and_resets_on_monday(tmp_path, monkeypatch):
    engine = spend.get_engine(f"sqlite:///{tmp_path / 'quota.db'}")
    monkeypatch.setattr(spend, "get_engine", lambda: engine)
    clock = Mock()
    clock.now.return_value = datetime(2026, 12, 27, 23, 59, 59, tzinfo=SHANGHAI)
    monkeypatch.setattr("core.infrastructure.weekly_budget.datetime", clock)

    async def charge(quota, dollars):
        (status,) = await quota.limits.status(scope=quota._scope())
        await quota.store.add_many([SpendEntry(key=status.key, usd=Decimal(dollars))])

    first = WeeklyBudget("42", 100)
    await charge(first, 89)
    assert await first.claim_warning() is None
    await charge(first, 1)
    claims = await asyncio.gather(*(WeeklyBudget("42", 100).claim_warning() for _ in range(4)))
    assert sum(item is not None for item in claims) == 1
    assert await first.remaining() == 10
    assert await WeeklyBudget("42", 100).claim_warning() is None

    other = WeeklyBudget("43", 100)
    await charge(other, 94)
    from core.application.qq.quota import claim_weekly_warning

    notice = await claim_weekly_warning("43", 100, WeeklyBudget)
    assert notice and "6%" in notice[0]
    clock.now.return_value += timedelta(seconds=1)
    assert await first.remaining() == 100
    await charge(first, 95)
    notice = await claim_weekly_warning("42", 100, WeeklyBudget)
    assert notice and "5%" in notice[0]
    await charge(other, 101)
    assert await other.claim_warning() is None
    engine.dispose()


@pytest.mark.asyncio
async def test_fractional_dollar_ceiling_uses_existing_spend_and_deduplicates(tmp_path, monkeypatch):
    from core.adapters.milky.quota import weekly_quota_text
    from core.contracts.errors import WeeklyQuotaExceeded
    from test.integration.acp_service import HarnessServer

    monkeypatch.setenv("HARNESS_BUDGET_DB", str(tmp_path / "budget.db"))
    monkeypatch.setenv("HYPERBOT_CONFIG", str(tmp_path / "env.toml"))
    monkeypatch.setenv("HYPERBOT_LOGFIRE_ENABLED", "false")
    server = HarnessServer()
    process = await server.start()
    monkeypatch.setattr(quota_module, "worker", process)
    engine = spend.get_engine(f"sqlite:///{tmp_path / 'budget.db'}")
    monkeypatch.setattr(spend, "get_engine", lambda: engine)
    try:
        quota = WeeklyBudget("7", 1)
        (status,) = await quota.limits.status(scope=quota._scope())
        entry = SpendEntry(key=status.key, usd=Decimal("0.904740"), tokens=101000, token="response-id")  # noqa: S106
        await quota.store.add_many([entry])
        await quota.store.add_many([entry])
        await quota.check()
        assert await quota.remaining() == Decimal("0.09526")
        assert "9.5%" in await weekly_quota_text("7")
        assert await quota.claim_warning()
        await quota.store.add_many([SpendEntry(key=status.key, usd=Decimal("0.09526"), tokens=1)])
        with pytest.raises(WeeklyQuotaExceeded):
            await WeeklyBudget("7", 1).check()
        assert "剩余 0%" in await weekly_quota_text("7")
        assert await WeeklyBudget("8", 1).remaining() == 1
    finally:
        await server.close()
        engine.dispose()
