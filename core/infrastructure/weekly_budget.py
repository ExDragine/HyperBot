"""Native Harness budget backed by the QQ spend ledger."""

from datetime import datetime, timedelta
from decimal import Decimal
from functools import partial
from hashlib import sha256

from core.contracts.errors import WeeklyQuotaExceeded
from core.contracts.quota import WarningReservation
from core.providers.pricing import response_price
from core.timeutil import SHANGHAI


class WeeklyBudget:
    """One QQ sender across all foreground chats, including locally delegated work."""

    def __init__(self, user_id: str, usd: float):
        from pydantic_ai_harness import SpendLimits
        from pydantic_ai_harness.spend_limits import Budget

        from core.infrastructure.spend import SqliteSpendStore

        # Bind the verified sender before delegation. Child deps cannot choose a different account.
        self._sender = sha256(f"qq:{user_id}".encode()).hexdigest()
        self.store = SqliteSpendStore()
        self.limits = SpendLimits(
            id="qq_weekly", store=self.store, price=response_price, on_unpriced="raise",
            budgets=[Budget(
                name="qq_weekly", window="total", usd=Decimal(str(usd)), warn_at=0.9,
                scope=self._scope, retain=timedelta(days=8),
            )],
        )

    def _scope(self, ctx=None) -> str:
        today = datetime.now(SHANGHAI).date()
        monday = today - timedelta(days=today.weekday())
        return f"{monday.isoformat()}:{self._sender}"

    async def check(self) -> None:
        if await self.limits.exhausted(scope=self._scope()):
            raise WeeklyQuotaExceeded

    async def remaining(self) -> Decimal:
        (status,) = await self.limits.status(scope=self._scope())
        if status.remaining_usd is None:
            raise RuntimeError("Missing weekly USD ceiling")
        # Concurrent responses can take the shared counter past the ceiling.
        return max(Decimal(0), status.remaining_usd)

    async def claim_warning(self) -> WarningReservation | None:
        """Recheck the current week after delivery, including concurrent spend."""
        scope = self._scope()
        (status,) = await self.limits.status(scope=scope)
        if not status.warning or status.exhausted or not status.usd_limit or not status.remaining_usd:
            return None
        if scope != self._scope() or not await self.store.claim_warning(status.key, status.spent.usd):
            return None
        return WarningReservation(status.remaining_usd, status.usd_limit, partial(self.store.release_warning, status.key))
