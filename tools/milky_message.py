import json
import re
from typing import cast

from nonebot import get_bot

from utils.agent_context import AgentContext
from utils.agents.runtime import conversation_workspace_key
from utils.milky_tools import (
    ToolInputError,
    configurable,
    format_forwarded_messages,
    format_message,
    input_error_text,
    require_group_id,
    require_peer,
    require_user_id,
)
from utils.tool_registry import ToolConfig, ToolContext, ToolFailure, tool

_DEFAULT_CONFIG = cast(ToolConfig, None)
_DEFAULT_RUNTIME = cast(ToolContext[AgentContext, dict], None)
_MAX_INLINE_TEXT_CHARS = 1000
_LONG_TEXT_FILE_NAME = "长文本.txt"
_MAX_FILE_TITLE_CHARS = 60
_INVALID_FILE_NAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]+')


def _text_file_name(title: str | None) -> str:
    stem = _INVALID_FILE_NAME_CHARS.sub(" ", title or "").rstrip(" .")
    if stem.lower().endswith(".txt"):
        stem = stem[:-4]
    stem = stem.lstrip(" .")[:_MAX_FILE_TITLE_CHARS].rstrip(" .")
    return f"{stem}.txt" if stem else _LONG_TEXT_FILE_NAME


async def _send_text(text: str, target: int, *, is_group: bool, file_title: str | None) -> str:
    bot = get_bot()
    if len(text) > _MAX_INLINE_TEXT_CHARS:
        payload = text.encode("utf-8")
        file_name = _text_file_name(file_title)
        file_id = (
            await bot.upload_group_file(group_id=target, raw=payload, file_name=file_name)
            if is_group
            else await bot.upload_private_file(user_id=target, raw=payload, file_name=file_name)
        )
        return f"文件 {file_name}，file_id={file_id}"
    response = (
        await bot.send_group_message(group_id=target, message=text)
        if is_group
        else await bot.send_private_message(user_id=target, message=text)
    )
    return f"message_seq={response.message_seq} time={response.time}"


@tool(response_format="content")
@input_error_text
async def send_plain_text(
    text: str,
    config: ToolConfig = _DEFAULT_CONFIG,
    *,
    file_title: str | None = None,
) -> str:
    """立即向当前 QQ 会话发送纯文本，不渲染 Markdown、不转图片。

    用于用户要求可复制的文字、代码、链接或明确要求不要图片的最终内容。
    保留原文和换行，Markdown 标记也按文字发送；不要用来发送思考或过程状态。
    目标由运行时会话决定，不能指定其他群或用户。成功后不要在最终回复中重复正文。
    超过 1000 字符时，以 UTF-8 的 TXT 附件发送完整正文。

    Args:
        text: 要发送的完整纯文本正文
        file_title: TXT 附件标题，优先用用户指定的标题，否则根据正文拟一个简短标题。仅在超过 1000 字符时使用，后缀会自动补齐。
    """
    if not text.strip():
        raise ToolInputError("纯文本消息不能为空。")
    context = configurable(config)
    is_group = context.get("group_id") not in (None, "", 0, "0")
    target = require_group_id(config=config) if is_group else require_user_id(config=config)
    if target <= 0:
        raise ToolInputError("当前会话 ID 必须为正整数。")

    from utils.message import sanitize_outgoing_text

    content = await sanitize_outgoing_text(text)
    if not content or not content.strip():
        raise ToolInputError("纯文本消息经内容检查后为空，未发送。")
    receipt = await _send_text(content, target, is_group=is_group, file_title=file_title)
    return f"已向当前会话发送正文，{receipt}。不要重复发送正文。"


@tool(response_format="content")
@input_error_text
async def send_private_message(
    message_text: str,
    user_id: int | None = None,
    config: ToolConfig = _DEFAULT_CONFIG,
    *,
    file_title: str | None = None,
) -> str:
    """发送私聊文本消息，超过 1000 字符时发送 UTF-8 TXT 附件。
    Args:
        message_text: 消息文本
        user_id: 可选好友 QQ 号，未传时使用当前用户上下文
        file_title: TXT 附件标题，优先用用户指定的标题，否则根据正文拟一个简短标题。仅在超过 1000 字符时使用，后缀会自动补齐。
    """
    resolved_user_id = require_user_id(user_id, config)
    return await _send_text(message_text, resolved_user_id, is_group=False, file_title=file_title)


@tool(response_format="content")
@input_error_text
async def send_group_message(
    message_text: str,
    group_id: int | None = None,
    config: ToolConfig = _DEFAULT_CONFIG,
    *,
    file_title: str | None = None,
) -> str:
    """发送群文本消息，超过 1000 字符时发送 UTF-8 TXT 附件。
    Args:
        message_text: 消息文本
        group_id: 可选群号，未传时使用当前群聊
        file_title: TXT 附件标题，优先用用户指定的标题，否则根据正文拟一个简短标题。仅在超过 1000 字符时使用，后缀会自动补齐。
    """
    resolved_group_id = require_group_id(group_id, config)
    return await _send_text(message_text, resolved_group_id, is_group=True, file_title=file_title)


@tool(response_format="content")
@input_error_text
async def get_message(
    message_scene: str,
    message_seq: int,
    peer_id: int | None = None,
    include_attachments: bool = False,
    attachment_index: int | None = None,
    config: ToolConfig = _DEFAULT_CONFIG,
    runtime: ToolContext[AgentContext, dict] = _DEFAULT_RUNTIME,
) -> str:
    """获取当前会话单条消息，可按需恢复历史图片和文件，再用 read_file 读取返回的路径。

    先通过历史查询确定消息及发送者；附件可来自同群其他成员，不限当前用户。
    不确定用户指哪一张时先澄清，不自动拿最近附件替代。每次最多加载 4 项。

    Args:
        message_scene: 当前会话场景，私聊用 friend，群聊用 group
        message_seq: 消息序列号
        peer_id: 可省略，仅允许当前会话 ID
        include_attachments: 是否恢复历史附件，默认只读消息文本和附件编号
        attachment_index: 可选原消息段的零基 segment_index；不是第几张成功下载的图片
    """
    resolved_peer_id, account_id = _message_target(message_scene, peer_id, config, runtime)
    if message_seq < 0 or (attachment_index is not None and attachment_index < 0):
        raise ToolInputError("消息序列号和 attachment_index 不能为负数。")
    if include_attachments:
        return await _message_with_attachments(
            message_scene, message_seq, resolved_peer_id, attachment_index, config, account_id,
        )
    if attachment_index is not None:
        raise ToolInputError("指定 attachment_index 时需设置 include_attachments=true。")
    bot = get_bot(str(account_id)) if account_id is not None else get_bot()
    if message_scene == "group" and str(getattr(bot, "self_id", "")).isdigit():
        from utils.database import get_engine
        from utils.database.qq_lifecycle import QqLifecycleStore

        if await QqLifecycleStore(get_engine()).recalled(int(bot.self_id), resolved_peer_id, [message_seq]):
            return "该消息已撤回。"
    message = await bot.get_message(
        message_scene=message_scene,
        peer_id=resolved_peer_id,
        message_seq=message_seq,
    )
    return format_message(message)


def _message_target(message_scene, peer_id, config, runtime):
    """Bind text and attachment reads to the same trusted QQ peer before calling the adapter."""
    cfg = configurable(config)
    context = getattr(runtime, "context", None)
    identity = (
        {"configurable": {"group_id": context.group_id, "user_id": context.user_id}}
        if context is not None else config
    )
    group_id = configurable(identity).get("group_id")
    current_scene = "group" if group_id not in (None, "", 0, "0") else "friend"
    current_peer = require_peer(current_scene, None, identity)
    if message_scene != current_scene or (peer_id is not None and peer_id != current_peer):
        raise ToolInputError("历史消息只能在当前会话内读取，请使用当前群聊或私聊。")
    conversation = getattr(context, "conversation", None)
    if conversation is not None and (
        conversation.platform != "qq" or conversation.conversation_id != str(current_peer)
        or conversation.kind != ("group" if current_scene == "group" else "private")
    ):
        raise ToolInputError("当前运行时会话与 QQ 目标不匹配。")
    account_id = conversation.account_id if conversation is not None else cfg.get("bot_user_id")
    return current_peer, account_id


async def _message_with_attachments(current_scene, message_seq, current_peer, attachment_index, config, account_id):
    from plugins.agent.historical_attachments import load_historical_attachments
    from plugins.agent.reply_context import MessageSource
    from utils.database import MessageDatabase

    cfg = configurable(config)
    workspace_key = conversation_workspace_key(current_peer, current_peer if current_scene == "group" else None)
    memory_dir = (cfg.get("virtual_roots") or {}).get(f"/memory/{workspace_key}/")
    if not memory_dir:
        raise ToolInputError("当前会话未挂载附件目录，无法读取历史附件。")
    bot = get_bot(str(account_id)) if account_id is not None else get_bot()
    result = await load_historical_attachments(
        bot, MessageSource(str(bot.self_id), current_scene, current_peer), message_seq, MessageDatabase(),
        workspace_key=workspace_key, memory_dir=memory_dir, attachment_index=attachment_index,
    )
    text = json.dumps(result, ensure_ascii=False)
    return ToolFailure(text) if "error" in result else text


@tool(response_format="content")
async def get_resource_temp_url(resource_id: str) -> str:
    """获取资源临时下载链接。
    Args:
        resource_id: 资源 ID
    """
    return await get_bot().get_resource_temp_url(resource_id=resource_id)


@tool(response_format="content")
async def get_forwarded_messages(forward_id: str) -> str:
    """获取合并转发消息内容。
    Args:
        forward_id: 合并转发 ID
    """
    messages = await get_bot().get_forwarded_messages(forward_id=forward_id)
    return format_forwarded_messages(messages)


@tool(response_format="content")
@input_error_text
async def recall_private_message(
    message_seq: int,
    user_id: int | None = None,
    config: ToolConfig = _DEFAULT_CONFIG,
) -> str:
    """撤回私聊消息。
    Args:
        message_seq: 消息序列号
        user_id: 可选好友 QQ 号，未传时使用当前用户上下文
    """
    resolved_user_id = require_user_id(user_id, config)
    await get_bot().recall_private_message(user_id=resolved_user_id, message_seq=message_seq)
    return f"已撤回私聊 {resolved_user_id} 的消息 {message_seq}"


@tool(response_format="content")
@input_error_text
async def recall_group_message(
    message_seq: int,
    group_id: int | None = None,
    config: ToolConfig = _DEFAULT_CONFIG,
) -> str:
    """撤回群消息。
    Args:
        message_seq: 消息序列号
        group_id: 可选群号，未传时使用当前群聊
    """
    resolved_group_id = require_group_id(group_id, config)
    await get_bot().recall_group_message(group_id=resolved_group_id, message_seq=message_seq)
    return f"已撤回群 {resolved_group_id} 的消息 {message_seq}"


@tool(response_format="content")
@input_error_text
async def mark_message_as_read(
    message_scene: str,
    message_seq: int,
    peer_id: int | None = None,
    config: ToolConfig = _DEFAULT_CONFIG,
) -> str:
    """标记消息为已读。
    Args:
        message_scene: 消息场景，friend、group 或 temp
        message_seq: 消息序列号，该消息及更早消息会被标为已读
        peer_id: 可选会话 ID，未传时按场景从当前上下文推断
    """
    resolved_peer_id = require_peer(message_scene, peer_id, config)
    await get_bot().mark_message_as_read(
        message_scene=message_scene,
        peer_id=resolved_peer_id,
        message_seq=message_seq,
    )
    return f"已将 {message_scene} 会话 {resolved_peer_id} 中消息 {message_seq} 及之前消息标为已读"
