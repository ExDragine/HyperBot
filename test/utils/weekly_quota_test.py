# ruff: noqa: S101
import asyncio
from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import Mock

import pytest
from pydantic_ai_harness.spend_limits import SpendEntry

from utils.agents import harness_controls
from utils.agents.harness_controls import WeeklyQuota
from utils.database import spend
from utils.timeutil import SHANGHAI


@pytest.mark.asyncio
async def test_warning_is_atomic_per_sender_and_resets_on_monday(tmp_path, monkeypatch):
    engine = spend.get_engine(f"sqlite:///{tmp_path / 'quota.db'}")
    monkeypatch.setattr(spend, "get_engine", lambda: engine)
    clock = Mock()
    clock.now.return_value = datetime(2026, 12, 27, 23, 59, 59, tzinfo=SHANGHAI)
    monkeypatch.setattr(harness_controls, "datetime", clock)

    async def charge(quota, dollars):
        (status,) = await quota.limits.status(scope=quota._scope())
        await quota.store.add_many([SpendEntry(key=status.key, usd=Decimal(dollars))])

    first = WeeklyQuota("42", 100)
    await charge(first, 89)
    assert await first.claim_warning() is None
    await charge(first, 1)
    claims = await asyncio.gather(*(WeeklyQuota("42", 100).claim_warning() for _ in range(4)))
    assert sum(item is not None for item in claims) == 1
    assert await first.remaining() == 10
    assert await WeeklyQuota("42", 100).claim_warning() is None

    other = WeeklyQuota("43", 100)
    await charge(other, 94)
    notice = await other.claim_warning()
    assert notice and "6%" in notice[1]
    clock.now.return_value += timedelta(seconds=1)
    assert await first.remaining() == 100
    await charge(first, 95)
    notice = await first.claim_warning()
    assert notice and "5%" in notice[1]
    await charge(other, 101)
    assert await other.claim_warning() is None
    engine.dispose()


@pytest.mark.asyncio
async def test_fractional_dollar_ceiling_uses_existing_spend_and_deduplicates(tmp_path, monkeypatch):
    from utils.agents.harness_controls import weekly_quota_text
    from utils.agents.tool_errors import WeeklyQuotaExceeded

    engine = spend.get_engine(f"sqlite:///{tmp_path / 'cost.db'}")
    monkeypatch.setattr(spend, "get_engine", lambda: engine)
    monkeypatch.setattr(harness_controls.EnvConfig, "QQ_WEEKLY_USD_LIMIT", 1.0)
    quota = WeeklyQuota("7", 1)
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
        await WeeklyQuota("7", 1).check()
    assert "剩余 0%" in await weekly_quota_text("7")
    assert await WeeklyQuota("8", 1).remaining() == 1
    engine.dispose()
