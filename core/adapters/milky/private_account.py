"""Delivery checks for a private, self-addressed Clockwork job."""

from nonebot import get_bots

from core.infrastructure.configs import current_config


def allowed(bot, user: str) -> bool:
    from .gateway import _message_gateway_blocked_by_access_policy

    config = current_config()
    return (
        config.AGENT_MODULE_ENABLED
        and get_bots().get(str(bot.self_id)) is bot
        and user.isdecimal()
        and int(user) > 0
        and str(bot.self_id) != user
        and not _message_gateway_blocked_by_access_policy(config, 0, int(user))
    )
