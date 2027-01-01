"""Account-bound weekly usage. Callers never receive a database or SDK budget."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol


@dataclass(frozen=True, slots=True)
class WarningReservation:
    remaining: Decimal
    limit: Decimal
    release: Callable[[], Awaitable[None]]


class QuotaAccount(Protocol):
    async def remaining(self) -> Decimal: ...
    async def claim_warning(self) -> WarningReservation | None: ...


class QuotaFactory(Protocol):
    def __call__(self, user_id: str, usd: float, /) -> QuotaAccount: ...
