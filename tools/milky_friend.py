from core.application.qq.milky_tools import format_records, input_error_text, require_qq_bot, require_user_id
from core.application.qq.platform_authorization import require_bot_owner
from core.capabilities.declarations import tool
from core.contracts.agent_context import EMPTY_CONTEXT, AgentContext


@tool
@input_error_text
async def send_friend_nudge(
    user_id: int | None = None,
    is_self: bool = False,
    context: AgentContext = EMPTY_CONTEXT,
) -> str:
    """发送好友戳一戳。
    Args:
        user_id: 可选好友 QQ 号，未传时使用当前用户上下文
        is_self: 是否向自己发送
    """
    resolved_user_id = require_user_id(user_id, context)
    await require_qq_bot(context).send_friend_nudge(user_id=resolved_user_id, is_self=is_self)
    return f"已向好友 {resolved_user_id} 发送戳一戳"


@tool
@input_error_text
async def send_profile_like(user_id: int, count: int = 1, context: AgentContext = EMPTY_CONTEXT) -> str:
    """发送个人名片点赞。
    Args:
        user_id: 好友 QQ 号
        count: 点赞次数
    """
    count = max(1, min(count, 10))
    await require_qq_bot(context).send_profile_like(user_id=user_id, count=count)
    return f"已给好友 {user_id} 名片点赞 {count} 次"


@tool
@input_error_text
async def delete_friend(
    user_id: int, context: AgentContext = EMPTY_CONTEXT,
) -> str:
    """删除好友。
    Args:
        user_id: 好友 QQ 号
    """
    require_bot_owner(context)
    await require_qq_bot(context).delete_friend(user_id=user_id)
    return f"已删除好友 {user_id}"


@tool
@input_error_text
async def get_friend_requests(limit: int = 20, is_filtered: bool = False, context: AgentContext = EMPTY_CONTEXT) -> str:
    """获取好友请求列表。
    Args:
        limit: 获取数量上限
        is_filtered: True 只获取被过滤请求，False 只获取未过滤请求
    """
    limit = max(1, min(limit, 100))
    requests = await require_qq_bot(context).get_friend_requests(limit=limit, is_filtered=is_filtered)
    return format_records(
        "好友请求",
        requests,
        ("initiator_id", "initiator_uid", "target_user_id", "state", "comment", "is_filtered"),
    )


@tool
@input_error_text
async def accept_friend_request(
    initiator_uid: str, is_filtered: bool = False, context: AgentContext = EMPTY_CONTEXT,
) -> str:
    """同意好友请求。
    Args:
        initiator_uid: 请求发起者 UID
        is_filtered: 是否是被过滤请求
    """
    require_bot_owner(context)
    await require_qq_bot(context).accept_friend_request(initiator_uid=initiator_uid, is_filtered=is_filtered)
    return f"已同意好友请求 {initiator_uid}"


@tool
@input_error_text
async def reject_friend_request(
    initiator_uid: str,
    is_filtered: bool = False,
    reason: str | None = None,
    context: AgentContext = EMPTY_CONTEXT,
) -> str:
    """拒绝好友请求。
    Args:
        initiator_uid: 请求发起者 UID
        is_filtered: 是否是被过滤请求
        reason: 可选拒绝理由
    """
    require_bot_owner(context)
    await require_qq_bot(context).reject_friend_request(initiator_uid=initiator_uid, is_filtered=is_filtered, reason=reason)
    return f"已拒绝好友请求 {initiator_uid}"
