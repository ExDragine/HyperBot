"""Owner authorization for bot-wide QQ account operations."""

from core.application.qq.milky_tools import ToolInputError
from core.application.qq.qq_services import services_for
from core.contracts.agent_context import AgentContext


def require_bot_owner(context: AgentContext) -> None:
    denied = "只有机器人超级用户才能执行此账号操作。"
    user_id = context.user_id
    if not user_id or (context.conversation is not None and context.conversation.platform != "qq"):
        raise ToolInputError(denied)
    try:
        authorized = services_for(context).is_bot_owner(str(user_id))
    except ImportError as exc:
        raise ToolInputError(denied) from exc
    if authorized is not True:
        raise ToolInputError(denied)
