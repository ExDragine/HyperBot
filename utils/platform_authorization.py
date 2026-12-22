"""Owner authorization for bot-wide QQ account operations."""

from nonebot import get_driver
from nonebot.adapters.milky import Adapter

from utils.agent_context import AgentContext
from utils.milky_tools import ToolInputError


def require_bot_owner(context: AgentContext) -> None:
    denied = "只有机器人超级用户才能执行此账号操作。"
    user_id = context.user_id
    if not user_id or (context.conversation is not None and context.conversation.platform != "qq"):
        raise ToolInputError(denied)
    owners = get_driver().config.superusers
    prefix = Adapter.get_name().split(maxsplit=1)[0].lower()
    if str(user_id) not in owners and f"{prefix}:{user_id}" not in owners:
        raise ToolInputError(denied)
