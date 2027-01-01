"""Wire the QQ quota query and low-balance notice to the same backend."""

from decimal import Decimal

from core.application.qq import quota
from core.bridge.client import worker
from core.contracts.quota import WarningReservation


class QuotaAccount:
    def __init__(self, user_id: str, limit: float):
        self.params = {"user": user_id}

    async def remaining(self):
        return Decimal((await worker.operation("quota/remaining", **self.params))["remaining"])

    async def claim_warning(self):
        receipt = await worker.operation("quota/claim", **self.params)
        if not receipt:
            return None

        async def release():
            await worker.operation("quota/release", token=receipt["token"])

        return WarningReservation(Decimal(receipt["remaining"]), Decimal(receipt["limit"]), release)


async def weekly_limit() -> float:
    return (await worker.operation("quota/limit"))["limit"]


async def weekly_quota_text(user_id: str) -> str:
    return await quota.weekly_quota_text(user_id, await weekly_limit(), QuotaAccount)


async def claim_weekly_warning(user_id: str):
    return await quota.claim_weekly_warning(user_id, await weekly_limit(), QuotaAccount)
