import functools
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal, TypedDict, get_args
from urllib.parse import ParseResult, unquote, urlparse

from nonebot import get_bot
from nonebot.adapters.milky import Bot

from utils.agent_context import EMPTY_CONTEXT, AgentContext
from utils.attachment_refs import format_attachment_refs
from utils.card_message import card_message_text
from utils.tool_registry import ToolFailure

MISSING_GROUP_ID = "缺少群号：请在群聊中使用，或显式传入 group_id。"
MISSING_USER_ID = "缺少用户号：请显式传入 user_id，或在用户上下文中使用。"
MessageScene = Literal["friend", "group", "temp"]
SCENES = frozenset(get_args(MessageScene))


class BinarySource(TypedDict, total=False):
    """Keyword arguments accepted by Milky binary uploads."""

    path: str
    url: str
    base64: str


def resolve_local_path(source: str, root_dir: str | None = None) -> Path | None:
    """Resolve *source* to an existing :class:`Path`.

    When *root_dir* is given, *source* MUST stay inside that sandbox —
    otherwise ``None`` is returned.  Absolute paths without *root_dir* are
    rejected for the same reason.
    """
    if root_dir:
        root = Path(root_dir).resolve()
        normalized = source.lstrip("/")
        candidate = (root / normalized).resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            return None
        if candidate.is_file():
            return candidate
        return None

    path = Path(source)
    if path.is_absolute():
        return None
    resolved = path.resolve()
    if resolved.is_file():
        return resolved
    return None


def resolve_virtual_path(source: str, virtual_roots: Mapping[str, str], *, blocked_paths=()) -> Path | None:
    """Resolve an agent virtual path against its explicitly mounted roots.

    Routes use the same virtual prefixes as the Harness workspace. The longest
    matching route wins, and reserved mounts cannot fall through to the default
    workspace route.
    """
    raw = source.strip()
    if not raw:
        return None
    virtual_path = raw if raw.startswith("/") else f"/{raw}"

    normalized_routes: list[tuple[str, Path]] = []
    for prefix, root_dir in virtual_roots.items():
        normalized_prefix = f"/{prefix.strip('/')}" if prefix != "/" else "/"
        if normalized_prefix != "/":
            normalized_prefix += "/"
        normalized_routes.append((normalized_prefix, Path(root_dir).resolve()))

    for prefix, root in sorted(normalized_routes, key=lambda item: len(item[0]), reverse=True):
        if prefix == "/":
            if virtual_path.startswith(("/memory/", "/skills/")):
                continue
            relative = virtual_path.lstrip("/")
        elif virtual_path.startswith(prefix):
            relative = virtual_path[len(prefix) :]
        else:
            continue

        candidate = (root / relative).resolve()
        try:
            canonical = prefix + candidate.relative_to(root).as_posix()
        except ValueError:
            return None
        if any(canonical == blocked or (blocked.endswith("/") and canonical.startswith(blocked)) for blocked in blocked_paths):
            return None
        return candidate if candidate.is_file() else None
    return None


def validate_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"无效的 URL：{url!r}，仅支持 http/https")


class ToolInputError(Exception):
    """工具入参或权限校验失败；文案可直接作为工具返回值给模型。"""


def require_qq_bot(context: AgentContext) -> Bot:
    """Resolve only the QQ account that owns this turn, including after reconnects."""
    return resolve_qq_bot(context.bot_user_id)


def resolve_qq_bot(account: str | None) -> Bot:
    """Resolve a bound Milky account for a live turn or scheduled delivery."""
    if not account:
        raise ToolInputError("当前会话未绑定 QQ 机器人账号。")
    try:
        bot = get_bot(str(account))
    except (KeyError, ValueError) as exc:
        raise ToolInputError("当前 QQ 机器人未连接。") from exc
    if not isinstance(bot, Bot) or str(bot.self_id) != str(account):
        raise ToolInputError("当前 QQ 机器人账号不匹配。")
    return bot


def _coerce_id(raw: int | str, *, label: str) -> int:
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise ToolInputError(f"{label}：{raw!r}") from exc


def require_group_id(group_id: int | str | None = None, context: AgentContext = EMPTY_CONTEXT) -> int:
    value = context.group_id if group_id is None else group_id
    if value is None or value == "":
        raise ToolInputError(MISSING_GROUP_ID)
    return _coerce_id(value, label="群号格式错误")


def require_user_id(user_id: int | str | None = None, context: AgentContext = EMPTY_CONTEXT) -> int:
    value = context.user_id if user_id is None else user_id
    if value is None or value == "":
        raise ToolInputError(MISSING_USER_ID)
    return _coerce_id(value, label="用户号格式错误")


def require_peer(message_scene: str, peer_id: int | str | None = None, context: AgentContext = EMPTY_CONTEXT) -> int:
    if message_scene not in SCENES:
        raise ToolInputError("message_scene 仅支持 friend、group 或 temp。")
    if peer_id is not None:
        return _coerce_id(peer_id, label="会话 ID 格式错误")
    if message_scene == "group":
        return require_group_id(context=context)
    return require_user_id(context=context)


def input_error_text(func):
    """把 :class:`ToolInputError` 变成工具的错误文案返回值。"""

    @functools.wraps(func)
    async def wrapper(*args, **kwargs):
        try:
            return await func(*args, **kwargs)
        except ToolInputError as exc:
            return ToolFailure(str(exc))

    return wrapper


def _file_source(
    parsed: ParseResult,
    uri: str,
    root_dir: str | None,
    virtual_roots: Mapping[str, str] | None,
    blocked_paths,
) -> BinarySource:
    path = unquote(parsed.path)
    if os.name == "nt" and not parsed.netloc and path.startswith("/") and path[2:4] == ":/":
        path = str(Path(path[1:]))
    if parsed.netloc and not path:
        path = unquote(parsed.netloc)
    if not path:
        raise ValueError(f"无效的文件 URI：{uri!r}")
    if virtual_roots is not None:
        if resolved := resolve_virtual_path(path, virtual_roots, blocked_paths=blocked_paths):
            return {"path": str(resolved)}
        raise ValueError("文件路径不存在或不在允许的挂载范围内")
    if root_dir is None:
        return {"path": path}
    root = Path(root_dir).resolve()
    candidate = (root / path.lstrip("/")).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        raise ValueError(f"无效的文件 URI：{uri!r}，文件路径不在允许的工作区内") from None
    return {"path": str(candidate)}


def binary_kwargs_from_uri(
    uri: str | None,
    root_dir: str | None = None,
    *,
    virtual_roots: Mapping[str, str] | None = None,
    blocked_paths=(),
) -> BinarySource:
    raw = (uri or "").strip()
    if not raw:
        return {}

    parsed = urlparse(raw)
    if parsed.scheme in ("http", "https"):
        validate_url(raw)
        return {"url": raw}
    if parsed.scheme == "file":
        return _file_source(parsed, raw, root_dir, virtual_roots, blocked_paths)
    if parsed.scheme == "base64":
        encoded = raw[len("base64://") :]
        if not encoded:
            raise ValueError(f"无效的文件 URI：{uri!r}")
        return {"base64": encoded}
    resolved = (
        resolve_virtual_path(raw, virtual_roots, blocked_paths=blocked_paths)
        if virtual_roots is not None
        else resolve_local_path(raw, root_dir)
    )
    if resolved is not None:
        return {"path": str(resolved)}

    raise ValueError(f"无效的文件 URI：{uri!r}，仅支持 file://、http(s)://、base64:// 或本地文件路径")


def dump_model(item: Any) -> dict[str, Any]:
    if isinstance(item, dict):
        return item
    if hasattr(item, "dict_"):
        return item.dict_()
    if hasattr(item, "model_dump"):
        return item.model_dump(exclude_none=True)
    if hasattr(item, "dict"):
        return item.dict(exclude_none=True)
    if hasattr(item, "__dict__"):
        return {key: value for key, value in vars(item).items() if not key.startswith("_")}
    return {"value": item}


def truncate_text(text: Any, limit: int = 80) -> str:
    value = str(text).replace("\n", " ").strip()
    if len(value) <= limit:
        return value
    return f"{value[: limit - 1]}..."


def format_key_values(data: Any, fields: list[str] | tuple[str, ...] | None = None) -> str:
    item = dump_model(data)
    ordered_fields = fields or tuple(item)
    return " ".join(f"{field}={truncate_text(item[field])}" for field in ordered_fields if item.get(field) is not None)


def format_records(title: str, records: list[Any], fields: list[str] | tuple[str, ...]) -> str:
    if not records:
        return f"{title}：无"
    lines = [f"{title}（{len(records)} 条）："]
    lines.extend("- " + format_key_values(record, fields) for record in records)
    return "\n".join(lines)


def segments_to_text(segments: list[dict] | None) -> str:
    if not segments:
        return ""
    parts: list[str] = []
    for segment in segments:
        segment_type = segment.get("type", "")
        segment_data = segment.get("data")
        data = segment_data if isinstance(segment_data, dict) else segment
        if segment_type == "text":
            parts.append(str(data.get("text", "")))
        elif segment_type == "markdown":
            parts.append(str(data.get("content", "")))
        elif segment_type in {"light_app", "xml"}:
            parts.append(card_message_text(segment_type, data))
        elif segment_type == "image":
            parts.append("[图片]")
        elif segment_type == "file":
            parts.append(f"[文件:{data.get('file_name') or '未命名'}]")
        else:
            parts.append(f"[不支持的消息段:{segment_type or 'unknown'}]")
    limit = 4096 if any(segment.get("type") in {"light_app", "xml"} for segment in segments) else 120
    return truncate_text("".join(parts), limit)


def format_message(message: Any) -> str:
    data = dump_model(message)
    text = segments_to_text(data.get("segments"))
    parts = [
        f"message_scene={data.get('message_scene', '')}",
        f"peer_id={data.get('peer_id', '')}",
        f"message_seq={data.get('message_seq', '')}",
        f"sender_id={data.get('sender_id', '')}",
        f"time={data.get('time', '')}",
        f"text={text}",
    ]
    return " ".join(parts) + format_attachment_refs(data.get("segments") or [])


def format_messages(title: str, messages: list[Any], next_message_seq: int | None = None) -> str:
    suffix = f"，next_message_seq={next_message_seq}" if next_message_seq is not None else ""
    if not messages:
        return f"{title}：无{suffix}"
    lines = [f"{title}（{len(messages)} 条{suffix}）："]
    lines.extend("- " + format_message(message) for message in messages)
    return "\n".join(lines)


def format_forwarded_messages(messages: list[Any]) -> str:
    if not messages:
        return "合并转发消息：无"
    lines = [f"合并转发消息（{len(messages)} 条）："]
    for message in messages:
        data = dump_model(message)
        lines.append(
            "- "
            f"message_seq={data.get('message_seq', '')} "
            f"sender_name={data.get('sender_name', '')} "
            f"time={data.get('time', '')} "
            f"text={segments_to_text(data.get('segments'))}"
        )
    return "\n".join(lines)


def format_files_info(group_id: int, info: Any) -> str:
    data = dump_model(info)
    files = data.get("files") or []
    folders = data.get("folders") or []
    lines = [f"群 {group_id} 文件（文件 {len(files)} 个，文件夹 {len(folders)} 个）："]
    lines.extend(
        "- folder " + format_key_values(folder, ("folder_id", "folder_name", "file_count"))
        for folder in folders
    )
    lines.extend(
        (
            "- file "
            + format_key_values(
                file_info,
                ("file_id", "file_name", "file_size", "parent_folder_id", "uploader_id"),
            )
        )
        for file_info in files
    )
    return "\n".join(lines)
