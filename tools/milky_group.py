from typing import Any, Literal

from core.application.qq.milky_tools import (
    ToolInputError,
    binary_kwargs_from_uri,
    dump_model,
    input_error_text,
    require_group_id,
    require_qq_bot,
    truncate_text,
)
from core.application.qq.platform_authorization import require_bot_owner
from core.capabilities.declarations import PlatformQuery, QueryContext, ToolFailure, tool
from core.contracts.agent_context import EMPTY_CONTEXT, AgentContext

_GroupRequestType = Literal["join_request", "invited_join_request"]
_REACTION_TYPES = {"face", "emoji"}
_GROUP_ADMIN_ROLES = {"admin", "owner"}
_GROUP_ADMIN_REQUIRED_MESSAGE = "只有目标群的群主或管理员才能执行此群管理操作。"


def _role_from_value(value: Any) -> str | None:
    if value in (None, ""):
        return None
    value = value.get("role") if isinstance(value, dict) else getattr(value, "role", value)
    if value in (None, ""):
        return None
    return str(value)


async def require_admin_group(
    group_id: int | None,
    context: AgentContext,
    *,
    bot,
) -> int:
    """解析目标群号并校验当前用户是群主/管理员，失败时抛出 :class:`ToolInputError`。"""
    resolved_group_id = require_group_id(group_id, context)
    if resolved_group_id != context.group_id or context.group_member_role not in _GROUP_ADMIN_ROLES:
        raise ToolInputError(_GROUP_ADMIN_REQUIRED_MESSAGE)
    user_id = context.user_id
    try:
        member = await bot.get_group_member_info(group_id=resolved_group_id, user_id=int(user_id), no_cache=True)
    except Exception as exc:
        raise ToolInputError("暂时无法核实请求者的群管理权限。") from exc
    if _role_from_value(member) not in _GROUP_ADMIN_ROLES:
        raise ToolInputError(_GROUP_ADMIN_REQUIRED_MESSAGE)
    return resolved_group_id


def _group_image_kwargs(image_uri: str | None, context: AgentContext):
    return binary_kwargs_from_uri(
        image_uri, virtual_roots=context.virtual_roots, blocked_paths=context.blocked_virtual_paths,
    )


def _format_announcements(group_id: int, announcements: list[Any]) -> str:
    if not announcements:
        return f"群 {group_id} 暂无公告。"

    lines = [f"群 {group_id} 公告（{len(announcements)} 条）："]
    for announcement in announcements:
        data = dump_model(announcement)
        parts = [
            f"id={data.get('announcement_id', '')}",
            f"user_id={data.get('user_id', '')}",
            f"time={data.get('time', '')}",
            f"content={truncate_text(data.get('content', ''))}",
        ]
        image_url = data.get("image_url")
        if image_url:
            parts.append(f"image_url={image_url}")
        lines.append("- " + " ".join(parts))
    return "\n".join(lines)


def _format_essence_messages(group_id: int, response: Any, page_index: int) -> str:
    data = dump_model(response)
    messages = data.get("messages") or []
    is_end = data.get("is_end")
    if not messages:
        return f"群 {group_id} 第 {page_index} 页暂无精华消息。is_end={is_end}"

    lines = [f"群 {group_id} 精华消息（第 {page_index} 页，{len(messages)} 条，is_end={is_end}）："]
    for message in messages:
        item = dump_model(message)
        lines.append(
            "- "
            f"message_seq={item.get('message_seq', '')} "
            f"sender={item.get('sender_name', '')}({item.get('sender_id', '')}) "
            f"operator={item.get('operator_name', '')}({item.get('operator_id', '')}) "
            f"operation_time={item.get('operation_time', '')}"
        )
    return "\n".join(lines)


def _format_notification(notification: Any) -> str:
    data = dump_model(notification)
    preferred = [
        "type",
        "group_id",
        "notification_seq",
        "state",
        "initiator_id",
        "target_user_id",
        "operator_id",
        "is_set",
        "is_filtered",
        "comment",
    ]
    parts = [f"{key}={truncate_text(data[key])}" for key in preferred if data.get(key) is not None]
    for key, value in data.items():
        if key not in preferred and value is not None:
            parts.append(f"{key}={truncate_text(value)}")
    return "- " + " ".join(parts)


def _format_notifications(notifications: list[Any], next_notification_seq: int | None) -> str:
    if not notifications:
        return f"未获取到群通知。next_notification_seq={next_notification_seq}"
    lines = [f"群通知（{len(notifications)} 条，next_notification_seq={next_notification_seq}）："]
    lines.extend(_format_notification(notification) for notification in notifications)
    return "\n".join(lines)


def _normalize_group_request_type(notification_type: str) -> _GroupRequestType | None:
    if notification_type in ("join_request", "invited_join_request"):
        return notification_type
    return None


@tool
@input_error_text
async def set_group_name(
    new_group_name: str,
    group_id: int | None = None,
    context: AgentContext = EMPTY_CONTEXT,
) -> str:
    """设置群名称。
    Args:
        new_group_name: 新群名称
        group_id: 可选群号，未传时使用当前群聊
    """
    bot = require_qq_bot(context)
    resolved_group_id = await require_admin_group(group_id, context, bot=bot)
    await bot.set_group_name(group_id=resolved_group_id, new_group_name=new_group_name)
    return f"已将群 {resolved_group_id} 的名称设置为：{new_group_name}"


@tool
@input_error_text
async def set_group_avatar(
    image_uri: str,
    group_id: int | None = None,
    context: AgentContext = EMPTY_CONTEXT,
) -> str:
    """设置群头像，支持 file://、http(s)://、base64:// 或本地文件路径。
    Args:
        image_uri: 头像文件 URI
        group_id: 可选群号，未传时使用当前群聊
    """
    bot = require_qq_bot(context)
    resolved_group_id = await require_admin_group(group_id, context, bot=bot)
    await bot.set_group_avatar(group_id=resolved_group_id, **_group_image_kwargs(image_uri, context))
    return f"已更新群 {resolved_group_id} 的头像"


@tool
@input_error_text
async def set_group_member_card(
    user_id: int,
    card: str,
    group_id: int | None = None,
    context: AgentContext = EMPTY_CONTEXT,
) -> str:
    """设置群成员名片。
    Args:
        user_id: 被设置的群成员 QQ 号
        card: 新群名片
        group_id: 可选群号，未传时使用当前群聊
    """
    bot = require_qq_bot(context)
    resolved_group_id = await require_admin_group(group_id, context, bot=bot)
    await bot.set_group_member_card(group_id=resolved_group_id, user_id=user_id, card=card)
    return f"已将群 {resolved_group_id} 内用户 {user_id} 的群名片设置为：{card}"


@tool
@input_error_text
async def set_group_member_special_title(
    user_id: int,
    special_title: str,
    group_id: int | None = None,
    context: AgentContext = EMPTY_CONTEXT,
) -> str:
    """设置群成员专属头衔。
    Args:
        user_id: 被设置的群成员 QQ 号
        special_title: 新专属头衔
        group_id: 可选群号，未传时使用当前群聊
    """
    bot = require_qq_bot(context)
    resolved_group_id = await require_admin_group(group_id, context, bot=bot)
    await bot.set_group_member_special_title(
        group_id=resolved_group_id,
        user_id=user_id,
        special_title=special_title,
    )
    return f"已将群 {resolved_group_id} 内用户 {user_id} 的专属头衔设置为：{special_title}"


@tool
@input_error_text
async def set_group_member_admin(
    user_id: int,
    is_set: bool = True,
    group_id: int | None = None,
    context: AgentContext = EMPTY_CONTEXT,
) -> str:
    """设置或取消群管理员。
    Args:
        user_id: 被设置的 QQ 号
        is_set: True 设置为管理员，False 取消管理员
        group_id: 可选群号，未传时使用当前群聊
    """
    bot = require_qq_bot(context)
    resolved_group_id = await require_admin_group(group_id, context, bot=bot)
    await bot.set_group_member_admin(group_id=resolved_group_id, user_id=user_id, is_set=is_set)
    action = "设置为管理员" if is_set else "取消管理员"
    return f"已将群 {resolved_group_id} 内用户 {user_id} {action}"


@tool
@input_error_text
async def set_group_member_mute(
    user_id: int,
    duration: int = 0,
    group_id: int | None = None,
    context: AgentContext = EMPTY_CONTEXT,
) -> str:
    """设置群成员禁言，duration 为 0 时取消禁言。
    Args:
        user_id: 被设置的 QQ 号
        duration: 禁言持续时间，单位秒；0 表示取消禁言
        group_id: 可选群号，未传时使用当前群聊
    """
    bot = require_qq_bot(context)
    resolved_group_id = await require_admin_group(group_id, context, bot=bot)
    if duration < 0:
        return ToolFailure("禁言时长不能为负数。")
    await bot.set_group_member_mute(group_id=resolved_group_id, user_id=user_id, duration=duration)
    if duration == 0:
        return f"已取消群 {resolved_group_id} 内用户 {user_id} 的禁言"
    return f"已将群 {resolved_group_id} 内用户 {user_id} 禁言 {duration} 秒"


@tool
@input_error_text
async def set_group_whole_mute(
    is_mute: bool = True,
    group_id: int | None = None,
    context: AgentContext = EMPTY_CONTEXT,
) -> str:
    """设置或取消群全员禁言。
    Args:
        is_mute: True 开启全员禁言，False 取消全员禁言
        group_id: 可选群号，未传时使用当前群聊
    """
    bot = require_qq_bot(context)
    resolved_group_id = await require_admin_group(group_id, context, bot=bot)
    await bot.set_group_whole_mute(group_id=resolved_group_id, is_mute=is_mute)
    action = "开启" if is_mute else "取消"
    return f"已{action}群 {resolved_group_id} 的全员禁言"


@tool
@input_error_text
async def kick_group_member(
    user_id: int,
    reject_add_request: bool = False,
    group_id: int | None = None,
    context: AgentContext = EMPTY_CONTEXT,
) -> str:
    """踢出群成员。
    Args:
        user_id: 被踢的 QQ 号
        reject_add_request: 是否拒绝后续加群申请
        group_id: 可选群号，未传时使用当前群聊
    """
    bot = require_qq_bot(context)
    resolved_group_id = await require_admin_group(group_id, context, bot=bot)
    await bot.kick_group_member(
        group_id=resolved_group_id,
        user_id=user_id,
        reject_add_request=reject_add_request,
    )
    suffix = "，并拒绝后续加群申请" if reject_add_request else ""
    return f"已将用户 {user_id} 移出群 {resolved_group_id}{suffix}"


@input_error_text
async def get_group_announcements(
    group_id: int | None = None,
    context: AgentContext = EMPTY_CONTEXT,
) -> str:
    """获取群公告列表。
    Args:
        group_id: 可选群号，未传时使用当前群聊
    """
    resolved_group_id = require_group_id(group_id, context)
    announcements = await require_qq_bot(context).get_group_announcements(group_id=resolved_group_id)
    return _format_announcements(resolved_group_id, announcements)


@PlatformQuery.with_context(get_group_announcements)
async def _get_group_announcements(ctx: QueryContext, group_id: int | None = None) -> str:
    return await get_group_announcements(group_id=group_id, context=ctx.deps)


@tool
@input_error_text
async def send_group_announcement(
    content: str,
    image_uri: str | None = None,
    group_id: int | None = None,
    context: AgentContext = EMPTY_CONTEXT,
) -> str:
    """发送群公告，可附带图片。
    Args:
        content: 公告内容
        image_uri: 可选公告图片 URI，支持 file://、http(s)://、base64:// 或本地文件路径
        group_id: 可选群号，未传时使用当前群聊
    """
    bot = require_qq_bot(context)
    resolved_group_id = await require_admin_group(group_id, context, bot=bot)
    await bot.send_group_announcement(
        group_id=resolved_group_id,
        content=content,
        **_group_image_kwargs(image_uri, context),
    )
    return f"已向群 {resolved_group_id} 发送群公告"


@tool
@input_error_text
async def delete_group_announcement(
    announcement_id: str,
    group_id: int | None = None,
    context: AgentContext = EMPTY_CONTEXT,
) -> str:
    """删除群公告。
    Args:
        announcement_id: 公告 ID
        group_id: 可选群号，未传时使用当前群聊
    """
    bot = require_qq_bot(context)
    resolved_group_id = await require_admin_group(group_id, context, bot=bot)
    await bot.delete_group_announcement(group_id=resolved_group_id, announcement_id=announcement_id)
    return f"已删除群 {resolved_group_id} 的公告 {announcement_id}"


@input_error_text
async def get_group_essence_messages(
    page_index: int = 0,
    page_size: int = 20,
    group_id: int | None = None,
    context: AgentContext = EMPTY_CONTEXT,
) -> str:
    """获取群精华消息列表。
    Args:
        page_index: 页码索引，从 0 开始
        page_size: 每页数量，范围 1-100
        group_id: 可选群号，未传时使用当前群聊
    """
    resolved_group_id = require_group_id(group_id, context)
    if page_index < 0:
        return ToolFailure("页码索引不能为负数。")
    page_size = max(1, min(page_size, 100))
    response = await require_qq_bot(context).get_group_essence_messages(
        group_id=resolved_group_id,
        page_index=page_index,
        page_size=page_size,
    )
    return _format_essence_messages(resolved_group_id, response, page_index)


@PlatformQuery.with_context(get_group_essence_messages)
async def _get_group_essence_messages(
    ctx: QueryContext, page_index: int = 0, page_size: int = 20, group_id: int | None = None,
) -> str:
    return await get_group_essence_messages(
        page_index=page_index, page_size=page_size, group_id=group_id, context=ctx.deps,
    )


@tool
@input_error_text
async def set_group_essence_message(
    message_seq: int,
    is_set: bool = True,
    group_id: int | None = None,
    context: AgentContext = EMPTY_CONTEXT,
) -> str:
    """设置或取消群精华消息。
    Args:
        message_seq: 消息序列号
        is_set: True 设置精华，False 取消精华
        group_id: 可选群号，未传时使用当前群聊
    """
    bot = require_qq_bot(context)
    resolved_group_id = await require_admin_group(group_id, context, bot=bot)
    await bot.set_group_essence_message(group_id=resolved_group_id, message_seq=message_seq, is_set=is_set)
    action = "设为精华" if is_set else "取消精华"
    return f"已将群 {resolved_group_id} 的消息 {message_seq} {action}"


@tool
@input_error_text
async def quit_group(
    group_id: int | None = None,
    context: AgentContext = EMPTY_CONTEXT,
) -> str:
    """退出群聊。
    Args:
        group_id: 可选群号，未传时使用当前群聊
    """
    bot = require_qq_bot(context)
    resolved_group_id = await require_admin_group(group_id, context, bot=bot)
    await bot.quit_group(group_id=resolved_group_id)
    return f"已退出群 {resolved_group_id}"


@tool
@input_error_text
async def send_group_message_reaction(
    message_seq: int,
    reaction: str,
    reaction_type: Literal["face", "emoji"] = "face",
    is_add: bool = True,
    group_id: int | None = None,
    context: AgentContext = EMPTY_CONTEXT,
) -> str:
    """发送或移除群消息表情回应。
    Args:
        message_seq: 要回应的消息序列号
        reaction: 表情 ID
        reaction_type: face 或 emoji
        is_add: True 添加回应，False 移除回应
        group_id: 可选群号，未传时使用当前群聊
    """
    if reaction_type not in _REACTION_TYPES:
        return ToolFailure("reaction_type 仅支持 face 或 emoji。")
    resolved_group_id = require_group_id(group_id, context)
    await require_qq_bot(context).send_group_message_reaction(
        group_id=resolved_group_id,
        message_seq=message_seq,
        reaction=reaction,
        reaction_type=reaction_type,
        is_add=is_add,
    )
    action = "添加" if is_add else "移除"
    return f"已{action}群 {resolved_group_id} 消息 {message_seq} 的 {reaction_type} 表情回应 {reaction}"


@tool
@input_error_text
async def send_group_nudge(
    user_id: int,
    group_id: int | None = None,
    context: AgentContext = EMPTY_CONTEXT,
) -> str:
    """发送群戳一戳。
    Args:
        user_id: 被戳的群成员 QQ 号
        group_id: 可选群号，未传时使用当前群聊
    """
    resolved_group_id = require_group_id(group_id, context)
    await require_qq_bot(context).send_group_nudge(group_id=resolved_group_id, user_id=user_id)
    return f"已向群 {resolved_group_id} 内用户 {user_id} 发送戳一戳"


@tool
@input_error_text
async def get_group_notifications(
    start_notification_seq: int | None = None,
    is_filtered: bool = False,
    limit: int = 20,
    context: AgentContext = EMPTY_CONTEXT,
) -> str:
    """获取群通知列表。
    Args:
        start_notification_seq: 可选起始通知序列号
        is_filtered: True 只获取被过滤通知，False 只获取未过滤通知
        limit: 获取数量上限，范围 1-100
    """
    limit = max(1, min(limit, 100))
    notifications, next_notification_seq = await require_qq_bot(context).get_group_notifications(
        start_notification_seq=start_notification_seq,
        is_filtered=is_filtered,
        limit=limit,
    )
    return _format_notifications(notifications, next_notification_seq)


@tool
@input_error_text
async def accept_group_request(
    notification_seq: int,
    notification_type: _GroupRequestType,
    group_id: int,
    is_filtered: bool = False,
    context: AgentContext = EMPTY_CONTEXT,
) -> str:
    """同意入群或邀请他人入群请求。
    Args:
        notification_seq: 请求对应的通知序列号
        notification_type: join_request 或 invited_join_request
        group_id: 请求所在群号
        is_filtered: 是否是被过滤请求
        context: 工具调用上下文
    """
    bot = require_qq_bot(context)
    resolved_group_id = await require_admin_group(group_id, context, bot=bot)
    normalized_type = _normalize_group_request_type(notification_type)
    if normalized_type is None:
        return ToolFailure("notification_type 仅支持 join_request 或 invited_join_request。")
    await bot.accept_group_request(
        notification_seq=notification_seq,
        notification_type=normalized_type,
        group_id=resolved_group_id,
        is_filtered=is_filtered,
    )
    return f"已同意群 {resolved_group_id} 的 {normalized_type} 请求 {notification_seq}"


@tool
@input_error_text
async def reject_group_request(
    notification_seq: int,
    notification_type: _GroupRequestType,
    group_id: int,
    is_filtered: bool = False,
    reason: str | None = None,
    context: AgentContext = EMPTY_CONTEXT,
) -> str:
    """拒绝入群或邀请他人入群请求。
    Args:
        notification_seq: 请求对应的通知序列号
        notification_type: join_request 或 invited_join_request
        group_id: 请求所在群号
        is_filtered: 是否是被过滤请求
        reason: 可选拒绝理由
        context: 工具调用上下文
    """
    bot = require_qq_bot(context)
    resolved_group_id = await require_admin_group(group_id, context, bot=bot)
    normalized_type = _normalize_group_request_type(notification_type)
    if normalized_type is None:
        return ToolFailure("notification_type 仅支持 join_request 或 invited_join_request。")
    await bot.reject_group_request(
        notification_seq=notification_seq,
        notification_type=normalized_type,
        group_id=resolved_group_id,
        is_filtered=is_filtered,
        reason=reason,
    )
    return f"已拒绝群 {resolved_group_id} 的 {normalized_type} 请求 {notification_seq}"


@tool
@input_error_text
async def accept_group_invitation(
    group_id: int, invitation_seq: int, context: AgentContext = EMPTY_CONTEXT,
) -> str:
    """同意他人邀请自身入群。
    Args:
        group_id: 群号
        invitation_seq: 邀请序列号
    """
    require_bot_owner(context)
    await require_qq_bot(context).accept_group_invitation(group_id=group_id, invitation_seq=invitation_seq)
    return f"已同意加入群 {group_id} 的邀请 {invitation_seq}"


@tool
@input_error_text
async def reject_group_invitation(
    group_id: int, invitation_seq: int, context: AgentContext = EMPTY_CONTEXT,
) -> str:
    """拒绝他人邀请自身入群。
    Args:
        group_id: 群号
        invitation_seq: 邀请序列号
    """
    require_bot_owner(context)
    await require_qq_bot(context).reject_group_invitation(group_id=group_id, invitation_seq=invitation_seq)
    return f"已拒绝加入群 {group_id} 的邀请 {invitation_seq}"
