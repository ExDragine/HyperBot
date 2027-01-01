"""Only confirmed failures are eligible for an explicit /news retry."""

import asyncio

from nonebot import get_bot, logger
from nonebot_plugin_alconna import Target, UniMessage

from core.infrastructure.milky_errors import milky_action_failure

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
            group_id = int(target)
            destination = Target.group(target)
            message = (
                UniMessage().image(raw=report["image"])
                if report.get("image")
                else UniMessage.text(render_text(report))
            )
            bot = get_bot(cfg.bot_id) if cfg.bot_id else None
        except Exception as exc:
            # The platform send has not been invoked yet.
            await repo.mark_delivery(report["id"], target, "failed", type(exc).__name__, token=token)
            continue

        try:
            async with asyncio.timeout(cfg.send_timeout):
                await message.send(target=destination, bot=bot)
        except asyncio.CancelledError:
            try:
                await asyncio.shield(repo.mark_delivery(report["id"], target, "unknown", "CancelledError", token=token))
            except Exception as exc:
                # Preserve cancellation. An unsettled lease expires to unknown.
                logger.warning("日报取消后的投递状态写入失败，等待租约到期。错误类型 {}", type(exc).__name__)
            raise
        except Exception as exc:
            state = "failed" if milky_action_failure(exc) is not None else "unknown"
            await repo.mark_delivery(report["id"], target, state, type(exc).__name__, token=token)
        else:
            # A persistence error after QQ accepted the send must never become retryable.
            await repo.mark_delivery(report["id"], target, "sent", token=token)
            sent.append(group_id)
    return sent
