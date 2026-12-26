from pathlib import Path
from urllib.parse import unquote, urlparse

from nonebot import logger
from nonebot.adapters.milky.message import MessageSegment
from pydantic_ai import RunContext

from utils.agent_context import EMPTY_CONTEXT, AgentContext
from utils.agent_protocol import AgentArtifact
from utils.alconna import UniMessage
from utils.milky_tools import (
    BinarySource,
    input_error_text,
    require_group_id,
    require_qq_bot,
    require_user_id,
    resolve_virtual_path,
    validate_url,
)
from utils.tool_registry import LocalQuery, ToolFailure, ToolResult, tool

_MEDIA_SOURCE_ERROR = (
    "媒体消息未加入回复：路径不存在、超出当前会话挂载范围，或不是有效的 HTTP(S) URL。"
    "请使用已确认存在的虚拟路径或 URL；若生成工具已返回工件，无需再次发送，直接完成最终回复。"
)


def _resolve_message_source(source: str, context: AgentContext) -> tuple[Path | None, str | None]:
    """Validate a source before constructing an artifact; no platform write occurs here."""
    try:
        validate_url(source)
    except ValueError:
        if "://" in source or source.startswith(("//", "\\\\")):
            return None, None
    else:
        return None, source
    try:
        path = resolve_virtual_path(source, context.virtual_roots, blocked_paths=context.blocked_virtual_paths)
    except (OSError, ValueError):
        path = None
    return path, None


async def get_weekly_quota(context: AgentContext = EMPTY_CONTEXT) -> str:
    """查询当前 QQ 发言者本周聊天 Token 额度的剩余百分比和进度条。只查本人，原样返回结果。"""
    from utils.agents.harness_controls import weekly_quota_text

    if not context.bot_user_id or not context.user_id:
        return ToolFailure("需要当前 QQ 会话的发言者身份才能查询周额度。")
    return await weekly_quota_text(context.user_id)


@LocalQuery.with_context(get_weekly_quota)
async def _weekly_quota_tool(ctx: RunContext[AgentContext]) -> str:
    return await get_weekly_quota(ctx.deps)


@tool
async def send_image(source: str, context: AgentContext = EMPTY_CONTEXT) -> ToolResult:
    """将已有图片加入本轮最终回复，由系统在本轮结束后自动发送。

    get_paint 已返回的图片工件会自动发送，无需再调用本工具，也不要编造图片路径。

    Args:
        source: 已存在的 Agent 虚拟路径（如 /photo.png、/memory/...）或 HTTP(S) URL
    """
    path, url = _resolve_message_source(source, context)
    if path is None and url is None:
        return ToolResult(ToolFailure(_MEDIA_SOURCE_ERROR), None)
    return ToolResult("构建了一个图片消息，将在本轮结束后自动发送", UniMessage.image(path=path, url=url))


@tool
async def send_audio(source: str, context: AgentContext = EMPTY_CONTEXT) -> ToolResult:
    """将已有音频加入本轮最终回复（以文件形式呈现），由系统在本轮结束后自动发送。

    Args:
        source: 已存在的 Agent 虚拟路径（如 /music.mp3、/memory/...）或 HTTP(S) URL
    """
    path, url = _resolve_message_source(source, context)
    if path is None and url is None:
        return ToolResult(ToolFailure(_MEDIA_SOURCE_ERROR), None)
    return ToolResult("构建了一个音频消息，将在本轮结束后自动发送", UniMessage.audio(path=path, url=url))


@tool
async def send_voice(source: str, context: AgentContext = EMPTY_CONTEXT) -> ToolResult:
    """将已有语音加入本轮最终回复（以语音条呈现），由系统在本轮结束后自动发送。

    Args:
        source: 已存在的 Agent 虚拟路径（如 /voice.wav、/memory/...）或 HTTP(S) URL
    """
    path, url = _resolve_message_source(source, context)
    if path is None and url is None:
        return ToolResult(ToolFailure(_MEDIA_SOURCE_ERROR), None)
    return ToolResult("构建了一个语音消息，将在本轮结束后自动发送", UniMessage.voice(path=path, url=url))


@tool
async def send_video(source: str, context: AgentContext = EMPTY_CONTEXT) -> ToolResult:
    """将已有视频加入本轮最终回复，由系统在本轮结束后自动发送。

    get_video 已返回的视频工件会自动发送，无需再调用本工具，也不要编造视频路径。

    Args:
        source: 已存在的 Agent 虚拟路径（如 /clip.mp4、/memory/...）或 HTTP(S) URL
    """
    path, url = _resolve_message_source(source, context)
    if path is None and url is None:
        return ToolResult(ToolFailure(_MEDIA_SOURCE_ERROR), None)
    return ToolResult("构建了一个视频消息，将在本轮结束后自动发送", UniMessage.video(path=path, url=url))


@tool
async def send_emoji(emoji_id: str) -> ToolResult:
    """将 QQ 表情加入本轮回复，由系统在本轮结束后自动发送。

    Args:
        emoji_id: QQ 表情 ID
    """
    emoji_id = emoji_id.strip()
    if not emoji_id:
        return ToolResult(ToolFailure("请提供 QQ 表情 ID。"))
    return ToolResult("构建了一个表情消息", AgentArtifact(kind="emoji", data=b"", mime_type="", emoji_id=emoji_id))


def _safe_file_name(name: str | None, path_or_url: str, local_path: Path | None) -> str:
    candidate = (name or "").strip()
    if not candidate and local_path is not None:
        candidate = local_path.name
    if not candidate:
        candidate = Path(unquote(urlparse(path_or_url).path)).name
    return Path(candidate.replace("\\", "/")).name or "attachment"


@tool
@input_error_text
async def send_file(
    path_or_url: str,
    name: str | None = None,
    context: AgentContext = EMPTY_CONTEXT,
) -> str:
    """向当前 QQ 会话上传文件，并在平台确认成功后返回结果。

    Args:
        path_or_url: Agent 工作区虚拟路径（含 /memory/...）或远程 HTTP(S) URL
        name: 可选文件显示名称；默认从路径或 URL 提取
    """
    virtual_roots = context.virtual_roots
    local_path = resolve_virtual_path(
        path_or_url, virtual_roots, blocked_paths=context.blocked_virtual_paths,
    ) if virtual_roots else None
    upload_kwargs: BinarySource
    if local_path is not None:
        upload_kwargs = {"path": str(local_path)}
    else:
        try:
            validate_url(path_or_url)
        except ValueError:
            return ToolFailure("文件发送失败：路径不存在、超出当前工作区，或不是有效的 HTTP(S) URL。")
        upload_kwargs = {"url": path_or_url}

    file_name = _safe_file_name(name, path_or_url, local_path)
    bot = require_qq_bot(context)
    try:
        raw_group_id = context.group_id
        if raw_group_id not in (None, ""):
            group_id = require_group_id(context=context)
            file_id = await bot.upload_group_file(
                group_id=group_id,
                **upload_kwargs,
                file_name=file_name,
            )
            return f"已发送群文件 {file_name}，file_id={file_id}"

        user_id = require_user_id(context=context)
        file_id = await bot.upload_private_file(
            user_id=user_id,
            **upload_kwargs,
            file_name=file_name,
        )
        return f"已发送私聊文件 {file_name}，file_id={file_id}"
    except Exception as exc:
        logger.warning("发送文件失败: {}", type(exc).__name__)
        return ToolFailure("文件发送失败：平台上传未成功，请检查文件是否仍存在以及机器人权限。", cause=exc)


def _message_seq(response) -> str:
    seq = getattr(response, "message_seq", None)
    if seq is None and isinstance(response, dict):
        seq = response.get("message_seq")
    return f"，message_seq={seq}" if seq is not None else ""


def _mention(user_id: str | int) -> MessageSegment:
    return MessageSegment.mention(int(user_id))


@tool
@input_error_text
async def send_at(
    user_id: str,
    group_id: int | None = None,
    context: AgentContext = EMPTY_CONTEXT,
) -> str:
    """@ 某个用户
    Args:
        user_id: 目标用户的 QQ 号或用户 ID
        group_id: 可选群号，未传时使用当前群聊
    """
    resolved_group_id = require_group_id(group_id, context)
    response = await require_qq_bot(context).send_group_message(
        group_id=resolved_group_id,
        message=[_mention(user_id)],
    )
    return f"已在群 {resolved_group_id} @ {user_id}{_message_seq(response)}"


@tool
@input_error_text
async def send_at_all(
    group_id: int | None = None,
    context: AgentContext = EMPTY_CONTEXT,
) -> str:
    """@ 全体成员
    Args:
        group_id: 可选群号，未传时使用当前群聊
    """
    from .milky_group import require_admin_group

    bot = require_qq_bot(context)
    resolved_group_id = await require_admin_group(group_id, context, bot=bot)
    response = await bot.send_group_message(
        group_id=resolved_group_id,
        message=[MessageSegment.mention_all()],
    )
    return f"已在群 {resolved_group_id} @全体成员{_message_seq(response)}"


@tool
@input_error_text
async def send_text_with_at(
    user_id: str,
    text: str,
    group_id: int | None = None,
    context: AgentContext = EMPTY_CONTEXT,
) -> str:
    """@ 某个用户并附带文字内容，适合回复或提醒特定用户
    Args:
        user_id: 目标用户的 QQ 号或用户 ID
        text: 附带的文字内容
        group_id: 可选群号，未传时使用当前群聊
    """
    resolved_group_id = require_group_id(group_id, context)
    response = await require_qq_bot(context).send_group_message(
        group_id=resolved_group_id,
        message=[_mention(user_id), MessageSegment.text(f" {text}")],
    )
    return f"已在群 {resolved_group_id} @ {user_id} 并发送消息{_message_seq(response)}"
