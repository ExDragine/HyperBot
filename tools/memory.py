import datetime
import zoneinfo
from collections.abc import Sequence
from typing import Literal

from core.application.qq.milky_tools import (
    ToolInputError,
    format_messages,
    input_error_text,
    require_peer,
    require_qq_bot,
)
from core.application.qq.qq_services import services_for
from core.attachment_refs import format_attachment_refs, message_segments
from core.capabilities.declarations import PlatformQuery, QueryContext, ToolFailure
from core.contracts.agent_context import AgentContext
from core.contracts.qq import HistoryMessage as Message
from core.contracts.qq import resolve_message_sender_user_id

_SHANGHAI = zoneinfo.ZoneInfo("Asia/Shanghai")
_MAX_PAGE_SIZE = 200
_MAX_OFFSET = 5000
_MAX_MEMORY_MESSAGES = 1000
_MIN_CONTENT_CHARS = 100
_MAX_CONTENT_CHARS = 4000


def _parse_datetime_to_ms(value: str, *, end_of_day: bool = False) -> int:
    """Parse a local date/time or ISO 8601 timestamp into Unix milliseconds."""
    raw = value.strip()
    if not raw:
        raise ValueError("时间不能为空")

    date_only = False
    try:
        parsed_date = datetime.date.fromisoformat(raw)
        date_only = parsed_date.isoformat() == raw
    except ValueError:
        pass

    try:
        parsed = datetime.datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(
            f"无法解析时间「{raw}」，请使用 YYYY-MM-DD、YYYY-MM-DD HH:MM 或 ISO 8601 格式"
        ) from exc

    if date_only and end_of_day:
        parsed = parsed.replace(hour=23, minute=59, second=59, microsecond=999000)
    parsed = (
        parsed.replace(tzinfo=_SHANGHAI)
        if parsed.tzinfo is None
        else parsed.astimezone(_SHANGHAI)
    )
    return int(parsed.timestamp() * 1000)


def _search_window(start_date: str | None, end_date: str | None) -> tuple[int | None, int | None]:
    try:
        start = _parse_datetime_to_ms(start_date) if start_date else None
        end = _parse_datetime_to_ms(end_date, end_of_day=True) if end_date else None
    except ValueError as exc:
        raise ToolInputError("日期格式错误，请使用 YYYY-MM-DD 或 ISO 8601 格式。") from exc
    if start is not None and end is not None and end <= start:
        raise ToolInputError("结束时间不能早于或等于开始时间。")
    return start, end


def _clean_optional_text(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


def _current_scope(context: AgentContext) -> tuple[int | None, int | None, int]:
    """Validate both the QQ conversation and its owning account before any lookup."""
    try:
        user_id = int(context.user_id) if context.user_id not in (None, "") else None
        group_id = int(context.group_id) if context.group_id not in (None, "") else None
    except (TypeError, ValueError) as exc:
        raise ToolInputError("用户上下文错误，无法读取聊天记忆。") from exc
    if group_id is None and user_id is None:
        raise ToolInputError("缺少当前会话上下文，无法读取聊天记忆。")
    raw = context.bot_user_id
    try:
        if raw is None or isinstance(raw, bool):
            raise ValueError("invalid bot identity")
        bot_id = int(raw)
        if bot_id <= 0:
            raise ValueError("invalid bot identity")
    except (TypeError, ValueError) as exc:
        raise ToolInputError("机器人上下文错误，无法读取聊天记忆。") from exc
    return user_id, group_id, bot_id


def _truncate_content(content: str, limit: int) -> str:
    cleaned = " ".join(content.split())
    if len(cleaned) <= limit:
        return cleaned
    return f"{cleaned[: limit - 1]}…"


def _format_message_line(msg: Message, content_max_chars: int, current_group_id: int | None) -> str:
    timestamp = datetime.datetime.fromtimestamp(msg.time / 1000, tz=_SHANGHAI).strftime("%Y-%m-%d %H:%M:%S")
    scope = f"群{msg.group_id}" if msg.group_id is not None else "私聊"
    message_id = msg.msg_id if msg.msg_id is not None else "无"
    name = msg.user_name or ("助手" if msg.role == "assistant" else str(msg.user_id))
    role_label = "助手" if msg.role == "assistant" else "用户"
    sender_user_id = resolve_message_sender_user_id(msg)
    sender_label = str(sender_user_id) if sender_user_id is not None else "未知"
    refs = format_attachment_refs(message_segments(msg.raw_segments_json)) if msg.group_id == current_group_id else ""
    return (
        f"- [{timestamp}] {scope} msg_id={message_id} user_id={sender_label} "
        f"{role_label}({name}): {_truncate_content(msg.content, content_max_chars)}{refs}"
    )


def _format_search_results(
    messages: Sequence[Message],
    *,
    sort: str,
    offset: int,
    limit: int,
    content_max_chars: int,
    current_group_id: int | None = None,
) -> str:
    sort_label = "相关度" if sort == "relevance" else "时间倒序"
    lines = [f"找到 {len(messages)} 条聊天记录（{sort_label}，offset={offset}）："]
    lines.extend(_format_message_line(msg, content_max_chars, current_group_id) for msg in messages)
    if len(messages) == limit and offset + len(messages) < _MAX_MEMORY_MESSAGES:
        lines.append(f"可能还有更多记录；下一页使用 offset={offset + len(messages)}。")
    if offset + len(messages) >= _MAX_MEMORY_MESSAGES:
        lines.append(f"⚠️ 已达到单次记忆任务最多 {_MAX_MEMORY_MESSAGES} 条记录的读取上限。")
    return "\n".join(lines)


def _format_recent_conversation(
    messages: Sequence[Message], *, content_max_chars: int, current_group_id: int | None = None,
) -> str:
    lines = [f"当前会话最近 {len(messages)} 条消息（按时间从早到晚）："]
    lines.extend(_format_message_line(msg, content_max_chars, current_group_id) for msg in reversed(messages))
    return "\n".join(lines)


@input_error_text
async def get_recent_conversation(
    context: AgentContext,
    limit: int = 10,
    content_max_chars: int = 400,
) -> str:
    """读取当前群聊或私聊的最近对话，按时间从早到晚返回。

    仅在已有上下文不足时调用。需要更长正文可提高 content_max_chars。
    不能指定其他会话；需要关键词、日期、用户或角色筛选时使用 search_messages。

    Args:
        limit: 返回的最近消息数，范围 1–100。
        content_max_chars: 每条消息最多返回字符数，范围 100–4000。
    """
    user_id, group_id, bot_user_id = _current_scope(context)
    query_limit = max(1, min(limit, 100))
    max_chars = max(_MIN_CONTENT_CHARS, min(content_max_chars, _MAX_CONTENT_CHARS))
    try:
        messages = await services_for(context).search_messages(
            group_id=group_id,
            user_id=user_id,
            content_query=None,
            target_user_id=None,
            target_user_name=None,
            msg_id=None,
            start_time=None,
            end_time=None,
            role=None,
            limit=query_limit,
            offset=0,
            sort="time",
            bot_user_id=bot_user_id,
        )
    except Exception as exc:
        return ToolFailure("最近对话读取失败，请稍后重试。", cause=exc)
    if not messages:
        return "当前会话还没有可用的历史消息。"
    return _format_recent_conversation(messages, content_max_chars=max_chars, current_group_id=group_id)


@PlatformQuery.with_context(get_recent_conversation)
async def _get_recent_conversation(
    ctx: QueryContext, limit: int = 10, content_max_chars: int = 400,
) -> str:
    return await get_recent_conversation(ctx.deps, limit=limit, content_max_chars=content_max_chars)


@input_error_text
async def search_messages(
    context: AgentContext,
    query: str | None = None,
    target_user_id: int | None = None,
    target_user_name: str | None = None,
    message_id: int | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    role: Literal["user", "assistant"] | None = None,
    sort: Literal["auto", "time", "relevance"] = "auto",
    limit: int = 10,
    offset: int = 0,
    content_max_chars: int = 400,
) -> str:
    """搜索当前群聊或私聊的本地聊天记忆。

    所有筛选条件都可选；不传条件时返回当前会话最近的消息。关键词查询默认按
    FTS5 相关度排序，其他查询默认按时间倒序。可通过 offset 分页，但单个记忆
    任务最多读取 1000 条记录。

    Args:
        query: 可选消息关键词，支持部分匹配。
        target_user_id: 可选群成员 QQ 号；私聊中只能是当前用户。
        target_user_name: 可选用户显示名称片段。
        message_id: 可选平台消息 ID。
        start_date: 可选起始时间，支持本地日期时间或 ISO 8601。
        end_date: 可选结束时间；仅日期时包含当天结束。
        role: 可选消息角色 user 或 assistant。
        sort: auto、time 或 relevance；relevance 必须提供 query。
        limit: 本页数量，范围 1–200。
        offset: 分页偏移，范围 0–5000；同一任务不要读取超过 1000 条。
        content_max_chars: 每条消息最多返回字符数，范围 100–4000。
    """
    content_query = _clean_optional_text(query)
    user_name_query = _clean_optional_text(target_user_name)
    if sort not in {"auto", "time", "relevance"}:
        return ToolFailure("排序方式错误：仅支持 auto、time 或 relevance。")
    if role not in {None, "user", "assistant"}:
        return ToolFailure("消息角色错误：仅支持 user 或 assistant。")
    if sort == "relevance" and not content_query:
        return ToolFailure("relevance 排序需要提供 query。")

    start_ms, end_ms = _search_window(start_date, end_date)
    current_user_id, group_id, bot_user_id = _current_scope(context)

    query_limit = max(1, min(limit, _MAX_PAGE_SIZE))
    query_offset = max(0, min(offset, _MAX_OFFSET))
    if query_offset >= _MAX_MEMORY_MESSAGES:
        return ToolFailure(f"单次记忆任务最多读取 {_MAX_MEMORY_MESSAGES} 条记录，请缩小查询范围。")
    query_limit = min(query_limit, _MAX_MEMORY_MESSAGES - query_offset)
    max_chars = max(_MIN_CONTENT_CHARS, min(content_max_chars, _MAX_CONTENT_CHARS))
    resolved_sort = "relevance" if content_query and sort != "time" else "time"

    try:
        messages = await services_for(context).search_messages(
            group_id=group_id,
            user_id=current_user_id,
            content_query=content_query,
            target_user_id=target_user_id,
            target_user_name=user_name_query,
            msg_id=message_id,
            start_time=start_ms,
            end_time=end_ms,
            role=role,
            limit=query_limit,
            offset=query_offset,
            sort=resolved_sort,
            bot_user_id=bot_user_id,
        )
    except Exception as exc:
        return ToolFailure("消息搜索失败，请稍后重试。", cause=exc)
    if not messages:
        return "未找到匹配的聊天记录。"
    return _format_search_results(
        messages,
        sort=resolved_sort,
        offset=query_offset,
        limit=query_limit,
        content_max_chars=max_chars,
        current_group_id=group_id,
    )


@PlatformQuery.with_context(search_messages)
async def _search_messages(
    ctx: QueryContext,
    query: str | None = None,
    target_user_id: int | None = None,
    target_user_name: str | None = None,
    message_id: int | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    role: Literal["user", "assistant"] | None = None,
    sort: Literal["auto", "time", "relevance"] = "auto",
    limit: int = 10,
    offset: int = 0,
    content_max_chars: int = 400,
) -> str:
    return await search_messages(
        ctx.deps, query=query, target_user_id=target_user_id, target_user_name=target_user_name,
        message_id=message_id, start_date=start_date, end_date=end_date, role=role, sort=sort,
        limit=limit, offset=offset, content_max_chars=content_max_chars,
    )


@input_error_text
async def get_history_messages(
    context: AgentContext,
    start_message_seq: int | None = None,
    limit: int = 10,
) -> str:
    """从 QQ 平台读取当前群聊或私聊的最近消息，不能指定其他会话。

    Args:
        start_message_seq: 可选起始消息序列号，用于继续向前分页。
        limit: 获取数量，范围 1–30。
    """
    _, group_id, _ = _current_scope(context)
    message_scene = "group" if group_id is not None else "friend"
    peer_id = require_peer(message_scene, context=context)
    bot = require_qq_bot(context)
    try:
        messages, next_message_seq = await bot.get_history_messages(
            message_scene=message_scene,
            peer_id=peer_id,
            start_message_seq=start_message_seq,
            limit=max(1, min(limit, 30)),
        )
    except Exception as exc:
        return ToolFailure("平台历史消息获取失败，请稍后重试。", cause=exc)
    if group_id is not None and str(getattr(bot, "self_id", "")).isdigit():
        sequences = [getattr(message, "message_seq", None) for message in messages]
        recalled = await services_for(context).recalled_history(int(bot.self_id), group_id, sequences)
        messages = [message for message, sequence in zip(messages, sequences, strict=True) if str(sequence) not in recalled]
    return format_messages("当前会话历史消息", messages, next_message_seq)


@PlatformQuery.with_context(get_history_messages)
async def _get_history_messages(
    ctx: QueryContext, start_message_seq: int | None = None, limit: int = 10,
) -> str:
    return await get_history_messages(ctx.deps, start_message_seq=start_message_seq, limit=limit)
