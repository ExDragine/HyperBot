"""Delivery checks for a private, self-addressed Clockwork job."""

from nonebot import get_bots
from pydantic_ai_harness import ArtifactScanner

from utils.configs import EnvConfig

_CREDENTIALS = ArtifactScanner(threats=(), extra_patterns={
    "private_credentials": r"sk-[\w-]{16,}|(?:password|api[_-]?key|token|密码|验证码|密钥)\s*[:=： ]|Bearer\s+\S+",
})


def allowed(bot, user, prompt):
    from .gateway import _message_gateway_blocked_by_access_policy

    return (
        EnvConfig.AGENT_MODULE_ENABLED
        and get_bots().get(str(bot.self_id)) is bot
        and user.isdecimal()
        and int(user) > 0
        and str(bot.self_id) != user
        and not _message_gateway_blocked_by_access_policy(0, int(user))
        and not _CREDENTIALS.scan(prompt).flagged
    )
