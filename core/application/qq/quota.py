"""Weekly quota presentation and the rules for reserving a QQ notice."""

from decimal import Decimal

from core.contracts.quota import QuotaFactory


async def claim_weekly_warning(user_id: str, limit: float, account: QuotaFactory):
    """The host may release a reservation only on a known delivery failure."""
    if not limit:
        return None
    warning = await account(user_id, limit).claim_warning()
    if warning is None:
        return None
    percent = _remaining_percent(warning.remaining, warning.limit)
    return f"这周还剩 {percent} 的聊天额度，周一零点恢复。", warning.release


async def weekly_quota_text(user_id: str, limit: float, account: QuotaFactory) -> str:
    """Read the same partition as admission without recording a model request."""
    if not limit:
        return "这周聊天不限额。"
    remaining = await account(user_id, limit).remaining()
    return _quota_report(remaining, Decimal(str(limit)))


def _remaining_percent(remaining: Decimal, limit: Decimal) -> str:
    if 0 < remaining * 1000 < limit:
        return "不足 0.1%"
    if 0 < (limit - remaining) * 1000 < limit:
        return "超过 99.9%"
    return f"{remaining / limit:.1%}".replace(".0%", "%")


def _quota_report(remaining: Decimal, limit: Decimal) -> str:
    # Reserve an empty/full bar for exactly zero/unused, even for large limits.
    percent = _remaining_percent(remaining, limit)
    width = 10
    filled = round(remaining / limit * width)
    if 0 < remaining < limit:
        filled = min(width - 1, max(1, filled))
    bar = "■" * filled + "□" * (width - filled)
    return f"本周聊天额度剩余 {percent}\n{bar}\n私聊和群聊共享，每周一北京时间 00:00 重置。"
