"""Toolbox settings commands and supporting logic."""

from dataclasses import dataclass

from arclet.alconna import Alconna, Args, Arparma, MultiVar, Subcommand
from nonebot import on_command
from nonebot.adapters.milky.event import MessageEvent

from core.adapters.milky.alconna import AlconnaQuery, Query, UniMessage, on_alconna
from core.adapters.milky.command_cards import CardRow, send_command_card
from core.bootstrap.services import bot_config
from core.infrastructure.configs import get_provider_profile
from core.infrastructure.database import GroupSettingsManager, get_engine
from models import get_model_display_name

model_cmd = on_command("model", priority=2, block=True, aliases={"模型", "模型设置"})
quota_cmd = on_command("quota", priority=2, block=True, aliases={"额度", "周额度"})


settings = on_alconna(
    Alconna(
        "set",
        Subcommand("model", alias={"模型"}, help_text="查看当前模型配置"),
        Subcommand(
            "wake",
            Subcommand(
                "add",
                Args["word", MultiVar(str, "*")],
                alias={"添加"},
                help_text="添加群聊唤醒词",
            ),
            Subcommand(
                "remove",
                Args["word", MultiVar(str, "*")],
                alias={"移除", "删除"},
                help_text="移除群聊唤醒词",
            ),
            Subcommand("clear", alias={"清空"}, help_text="清空群聊唤醒词"),
            alias={"唤醒词"},
            help_text="查看或管理群聊唤醒词",
        ),
    ),
    aliases={"设置"},
    skip_for_unmatch=False,
    auto_send_output=False,
    use_cmd_start=True,
    priority=2,
    block=True,
)


@dataclass(frozen=True, slots=True)
class SetMenuItem:
    command: str
    description: str
    group_only: bool = False
    admin_only: bool = False


SET_MENU_ITEMS = (
    SetMenuItem("/set model", "查看当前模型配置（兼容 /model）"),
    SetMenuItem("/set wake", "查看当前群唤醒词", group_only=True),
    SetMenuItem("/set wake add <词>", "添加唤醒词", group_only=True, admin_only=True),
    SetMenuItem("/set wake remove <词>", "移除唤醒词", group_only=True, admin_only=True),
    SetMenuItem("/set wake clear", "清空唤醒词", group_only=True, admin_only=True),
)


SET_WAKE_KEY = "wake_word"


def _model_display_name(model: str, provider: str) -> str:
    try:
        provider_type = str(get_provider_profile(provider).get("type", "")).strip().lower()
    except ValueError:
        provider_type = ""
    return get_model_display_name(provider_type, model)


def _event_group_id(event: MessageEvent) -> int | None:
    if getattr(event.data, "message_scene", None) != "group":
        return None
    group = getattr(event.data, "group", None)
    group_id = getattr(group, "group_id", None)
    return int(group_id) if group_id is not None else None


def _is_group_admin_or_owner(event: MessageEvent) -> bool:
    """检查发送者是否为群主或管理员。"""
    if _event_group_id(event) is None:
        return False
    member = getattr(event.data, "group_member", None)
    return bool(member and member.role in ("admin", "owner"))


def _set_menu_rows(event: MessageEvent) -> list[CardRow]:
    is_group = _event_group_id(event) is not None
    is_admin = _is_group_admin_or_owner(event)
    return [
        CardRow(item.command, item.description)
        for item in SET_MENU_ITEMS
        if (is_group or not item.group_only) and (is_admin or not item.admin_only)
    ]


async def _current_model_rows() -> list[CardRow]:
    from core.bridge.client import worker

    info = await worker.operation("model/info")

    def row(label: str, model: str, provider: str) -> CardRow:
        return CardRow(label, _model_display_name(model, provider))

    rows = [
        CardRow("对话模型", info["advanced"]),
        CardRow("辅助模型", info["basic"]),
    ]
    snapshot = bot_config()
    if snapshot.PAINT_MODULE_ENABLED:
        rows.append(row("绘图模型", snapshot.PAINT_MODEL, snapshot.PAINT_MODEL_PROVIDER))
    if snapshot.VIDEO_MODULE_ENABLED:
        rows.append(row("视频模型", snapshot.VIDEO_MODEL, snapshot.VIDEO_MODEL_PROVIDER))
    return rows


async def _send_current_model_summary() -> None:
    await send_command_card("当前模型配置", await _current_model_rows())


async def _is_plain_wake(_event, _bot, _state, result: Arparma) -> bool:
    wake = result.query("wake", None)
    return wake is not None and not wake.subcommands


async def _require_group(event: MessageEvent) -> int | None:
    """Return the group id or send the group-only notice and return ``None``."""
    group_id = _event_group_id(event)
    if group_id is None:
        await UniMessage.text("⚠️ 此命令仅支持群聊。").send()
        return None
    return group_id


async def _require_group_admin(event: MessageEvent) -> int | None:
    """Group-only plus admin-only guard for the wake-word write commands."""
    group_id = await _require_group(event)
    if group_id is None:
        return None
    if not _is_group_admin_or_owner(event):
        await UniMessage.text("⚠️ 只有群主或管理员才能修改唤醒词。").send()
        return None
    return group_id


def _group_settings() -> GroupSettingsManager:
    return GroupSettingsManager(get_engine())


def _set_wake_add(group_id: int, word: str) -> str:
    if not word.strip():
        return "⚠️ 唤醒词不能为空。"
    word = word.strip()
    existing = _group_settings().get(group_id, SET_WAKE_KEY)
    if word in existing:
        return f"⚠️ 唤醒词「{word}」已存在。当前唤醒词：{', '.join(existing)}"
    _group_settings().set(group_id, SET_WAKE_KEY, word)
    updated = _group_settings().get(group_id, SET_WAKE_KEY)
    return f"✅ 唤醒词「{word}」已添加。当前唤醒词：{', '.join(updated)}"


def _set_wake_remove(group_id: int, word: str) -> str:
    word = word.strip()
    if not word:
        return "⚠️ 要移除的唤醒词不能为空。"
    removed = _group_settings().remove(group_id, SET_WAKE_KEY, word)
    if not removed:
        existing = _group_settings().get(group_id, SET_WAKE_KEY)
        if existing:
            return f"⚠️ 未找到唤醒词「{word}」。当前唤醒词：{', '.join(existing)}"
        return f"⚠️ 未找到唤醒词「{word}」，且当前群未设置任何唤醒词。"
    words = _group_settings().get(group_id, SET_WAKE_KEY)
    if words:
        return f"✅ 唤醒词「{word}」已移除。当前唤醒词：{', '.join(words)}"
    return f"✅ 唤醒词「{word}」已移除。将使用默认唤醒词「{bot_config().BOT_NAME}」。"


def _set_wake_clear(group_id: int) -> str:
    count = _group_settings().clear(group_id, SET_WAKE_KEY)
    snapshot = bot_config()
    if count == 0:
        return f"当前群未设置唤醒词，无需清空。使用默认唤醒词「{snapshot.BOT_NAME}」。"
    return f"✅ 已清空 {count} 个唤醒词，将使用默认唤醒词「{snapshot.BOT_NAME}」。"


@settings.assign("$main")
async def handle_set_menu(event: MessageEvent):
    await send_command_card("设置菜单", _set_menu_rows(event))


@settings.assign("model")
async def handle_set_model():
    await _send_current_model_summary()


@settings.assign("wake", additional=_is_plain_wake)
async def handle_set_wake_show(event: MessageEvent):
    group_id = await _require_group(event)
    if group_id is None:
        return
    words = _group_settings().get(group_id, SET_WAKE_KEY)
    if words:
        await send_command_card("当前群唤醒词", [CardRow(word) for word in words])
    else:
        await UniMessage.text(f"当前群未设置唤醒词，使用默认唤醒词「{bot_config().BOT_NAME}」。").send()


@settings.assign("wake.add")
async def handle_set_wake_add(
    event: MessageEvent,
    words: Query[tuple[str, ...]] = AlconnaQuery("wake.add.word"),  # noqa: B008
):
    group_id = await _require_group_admin(event)
    if group_id is None:
        return
    word = " ".join(words.result)
    if not word:
        await UniMessage.text("⚠️ 用法：/set wake add <唤醒词>").send()
        return
    await UniMessage.text(_set_wake_add(group_id, word)).send()


@settings.assign("wake.remove")
async def handle_set_wake_remove(
    event: MessageEvent,
    words: Query[tuple[str, ...]] = AlconnaQuery("wake.remove.word"),  # noqa: B008
):
    group_id = await _require_group_admin(event)
    if group_id is None:
        return
    word = " ".join(words.result)
    if not word:
        await UniMessage.text("⚠️ 用法：/set wake remove <唤醒词>").send()
        return
    await UniMessage.text(_set_wake_remove(group_id, word)).send()


@settings.assign("wake.clear")
async def handle_set_wake_clear(event: MessageEvent):
    group_id = await _require_group_admin(event)
    if group_id is None:
        return
    await UniMessage.text(_set_wake_clear(group_id)).send()


@model_cmd.handle()
async def handle_model():
    await _send_current_model_summary()


@quota_cmd.handle()
async def handle_quota(event: MessageEvent):
    """Stay available even when the next model request would be refused."""
    from sqlalchemy.exc import SQLAlchemyError

    from core.adapters.milky.quota import weekly_quota_text

    try:
        report = await weekly_quota_text(event.get_user_id())
    except SQLAlchemyError:
        report = "暂时无法读取本周聊天额度，请稍后再试。"
    await UniMessage.text(report).send()
