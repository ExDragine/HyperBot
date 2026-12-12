"""Per-target QQ delivery; failures need an explicit /news retry."""

import asyncio

from nonebot import get_bot
from nonebot_plugin_alconna import Target, UniMessage

from .rendering import render_text


async def deliver(repo, report, targets, cfg, *, stage=True):
    target_ids = {str(target) for target in targets}
    if stage:
        await repo.stage_deliveries(report["id"], list(target_ids))
    sent = []
    for target in sorted(target_ids):
        token = await repo.claim_delivery(report["id"], target, ttl=cfg.send_timeout + 30)
        if not token:
            continue
        try:
            message = (
                UniMessage().image(raw=report["image"])
                if report.get("image")
                else UniMessage.text(render_text(report))
            )
            bot = get_bot(cfg.bot_id) if cfg.bot_id else None
            async with asyncio.timeout(cfg.send_timeout):
                await message.send(target=Target.group(target), bot=bot)
        except asyncio.CancelledError:
            await asyncio.shield(repo.mark_delivery(report["id"], target, "unknown", "CancelledError", token=token))
            raise
        except Exception as exc:
            await repo.mark_delivery(report["id"], target, "failed", type(exc).__name__, token=token)
        else:
            # A persistence error after QQ accepted the send must never become retryable.
            await repo.mark_delivery(report["id"], target, "sent", token=token)
            sent.append(int(target))
    return sent
