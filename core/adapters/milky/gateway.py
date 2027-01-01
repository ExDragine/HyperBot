"""QQ Agent gateway handling."""

import re
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from nonebot.adapters.milky.event import MessageEvent

from core.adapters.milky import storage
from core.application.qq.qq_request import ACTIVE_TRIGGER_STRIP_CHARS
from core.bridge.client import AcpDecisionProvider
from core.decision.reply_gate import score_reply_gate
from core.infrastructure.configs import RuntimeConfig, config_scope, current_config
from core.infrastructure.database import GroupSettingsManager, get_engine

type HistoryLoader = Callable[[int], Awaitable[list[dict[str, Any]]]]

REPLY_CHECK_HISTORY_LIMIT = 4
REPLY_CHECK_INTERVAL_SECONDS = 15
REPLY_CHECK_GROUP_COOLDOWN_SECONDS = 120
REPLY_CHECK_ACTIVE_GROUP_WINDOW_SECONDS = 60
REPLY_CHECK_ACTIVE_GROUP_MESSAGE_LIMIT = 20


ACTIVE_TRIGGER_STOP_KEYWORDS = (
    "别回",
    "不要回",
    "不用回",
    "无需回复",
    "别说话",
    "不要说话",
    "别理",
    "闭嘴",
    "停止回复",
    "别回复",
)


ACTIVE_TRIGGER_LOW_INFO_PHRASES = {
    "h",
    "hh",
    "hhh",
    "哈哈",
    "哈哈哈",
    "哈哈哈哈",
    "笑死",
    "草",
    "乐",
    "好",
    "好的",
    "收到",
    "嗯",
    "嗯嗯",
    "哦",
    "噢",
    "啊",
    "诶",
}


_reply_check_next_at: dict[int, float] = {}


def _reply_check_content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return str(content or "")

    parts = []
    for item in content:
        if not isinstance(item, dict):
            parts.append(str(item))
            continue
        item_type = item.get("type")
        if item_type == "text":
            parts.append(str(item.get("text", "")))
        elif item_type:
            labels = {
                "image": "图片",
                "image_url": "图片",
                "audio": "语音",
                "video": "视频",
                "file": "文件",
            }
            parts.append(f"[{labels.get(item_type, item_type)}]")
    return "\n".join(part for part in parts if part)


def _active_trigger_content(plaintext: str, wake_words: list[str] | tuple[str, ...]) -> str:
    text = plaintext.strip()
    for wake_word in sorted((word for word in wake_words if word), key=len, reverse=True):
        if text.startswith(wake_word):
            return text[len(wake_word) :].strip(ACTIVE_TRIGGER_STRIP_CHARS)
    return text.strip(ACTIVE_TRIGGER_STRIP_CHARS)


def is_bare_call(segments: list[dict], bot_id: str | int, wake_words: list[str] | tuple[str, ...]) -> bool:
    """Only a nickname or a real self-mention may stand in for a request."""
    parts = []
    mentioned = False
    for segment in segments:
        kind, data = segment.get("type"), segment.get("data", {})
        if kind in {"text", "markdown"}:
            parts.append(data.get("text" if kind == "text" else "content") or "")
        elif kind == "mention" and str(data.get("user_id")) == str(bot_id):
            mentioned = True
        else:
            return False
    text = "".join(parts).strip().casefold()
    punctuation = " ，,。.!！?？~～…、：:"
    if mentioned and not text.strip(punctuation):
        return True
    return any(
        word and text.startswith(word.casefold()) and not text[len(word.casefold()):].strip(punctuation)
        for word in wake_words
    )


def _message_gateway_user_id(event: MessageEvent) -> int | str:
    user_id_raw = event.get_user_id()
    try:
        return int(user_id_raw)
    except ValueError:
        return user_id_raw


def _message_gateway_blocked_by_access_policy(config: RuntimeConfig, group_id: int, user_id: int | str) -> bool:
    if group_id != 0 and config.AGENT_WHITELIST_MODE and group_id not in config.AGENT_WHITELIST_GROUP_LIST:
        return True
    if group_id in config.AGENT_BLACKLIST_GROUP_LIST:
        return True
    if config.AGENT_WHITELIST_MODE and user_id not in config.AGENT_WHITELIST_PERSON_LIST:
        return True
    return user_id in config.AGENT_BLACKLIST_PERSON_LIST


async def _reply_check_group_is_active(group_id: int, now_ms: int) -> bool:
    since_time = now_ms - REPLY_CHECK_ACTIVE_GROUP_WINDOW_SECONDS * 1000
    message_count = await storage.get_database().count_group_messages_since(group_id=group_id, since_time=since_time)
    return message_count > REPLY_CHECK_ACTIVE_GROUP_MESSAGE_LIMIT


async def _reply_check_should_reply(group_id: int, plaintext: str, load_history: HistoryLoader) -> bool:
    if not plaintext.strip() or time.monotonic() < _reply_check_next_at.get(group_id, 0):
        return False

    # Reserve before the first await so concurrent messages cannot both enter.
    _reply_check_next_at[group_id] = float("inf")
    interval = REPLY_CHECK_INTERVAL_SECONDS
    try:
        if await _reply_check_group_is_active(group_id, int(time.time() * 1000)):
            return False
        messages = await load_history(REPLY_CHECK_HISTORY_LIMIT)
        history = [
            {"role": conv.get("role", "user"), "content": _reply_check_content_text(conv.get("content", ""))}
            for conv in messages[-REPLY_CHECK_HISTORY_LIMIT:]
        ]
        prompt = Path(__file__).resolve().parent / "prompts" / "reply_check.md"
        with open(prompt, encoding="utf-8") as f:
            instructions = f.read().format(name=current_config().BOT_NAME)
        score = await score_reply_gate(
            AcpDecisionProvider(), plaintext, history, instructions=instructions,
        )
        if score.should_reply:
            interval = REPLY_CHECK_GROUP_COOLDOWN_SECONDS
        return score.should_reply
    except Exception as error:  # noqa: BLE001 - unsolicited replies must fail closed
        from nonebot import logger

        logger.warning("Reply decision failed, staying silent: {}", type(error).__name__)
        return False
    finally:
        _reply_check_next_at[group_id] = time.monotonic() + interval


async def _active_trigger_should_reply(plaintext: str, wake_words: list[str] | tuple[str, ...]) -> bool:
    trigger_text = _active_trigger_content(plaintext, wake_words)
    compact_text = re.sub(r"[\W_]+", "", trigger_text.lower())
    if not compact_text:
        return True
    return compact_text not in ACTIVE_TRIGGER_LOW_INFO_PHRASES


async def message_gateway(event: MessageEvent, load_history: HistoryLoader, *, config: RuntimeConfig | None = None) -> bool:
    with config_scope(config or current_config()) as snapshot:
        return await _check_gateway(event, load_history, snapshot)


async def _check_gateway(event: MessageEvent, load_history: HistoryLoader, config: RuntimeConfig) -> bool:
    group_id = event.data.group.group_id if event.data.group else 0
    user_id = _message_gateway_user_id(event)
    if _message_gateway_blocked_by_access_policy(config, group_id, user_id):
        return False
    if group_id == 0 and (event.is_tome() or event.to_me):
        return True
    segments = getattr(event.data, "segments", [])
    plaintext = (
        "".join(
            str(segment.get("data", {}).get("content" if segment.get("type") == "markdown" else "text", ""))
            for segment in segments if segment.get("type") in {"text", "markdown"}
        ) if any(segment.get("type") == "markdown" for segment in segments) else event.get_plaintext()
    ).strip()
    wake_words = _get_wake_words(group_id)
    active_triggered = event.is_tome() or event.to_me or any(plaintext.startswith(w) for w in wake_words)
    channel = None
    if group_id != 0:
        from .group_channel import ingress

        current = ingress.get()
        channel = current if current and current.event is event else None
        # Honor explicit requests for silence even without a mention.
        compact = re.sub(r"[\W_]+", "", _active_trigger_content(plaintext, wake_words))
        if any(keyword in compact for keyword in ACTIVE_TRIGGER_STOP_KEYWORDS):
            return False
        if active_triggered and not await _active_trigger_should_reply(plaintext, wake_words):
            return False
    auto_reply_allowed = group_id not in config.AGENT_AUTO_REPLY_BLACKLIST_GROUP_LIST and (
        not config.AGENT_AUTO_REPLY_WHITELIST_MODE or group_id in config.AGENT_AUTO_REPLY_WHITELIST_GROUP_LIST
    )
    if channel:
        channel.wake_prefix = next(
            (word for word in sorted(wake_words, key=len, reverse=True) if word and plaintext.startswith(word)), "",
        )
        channel.call_text = channel.call_text or (
            plaintext if active_triggered and is_bare_call(segments, event.self_id, wake_words) else ""
        )
        # Only eligible, unaddressed messages may spend a proactive reply check.
        return await channel.route(
            addressed=active_triggered, proactive=auto_reply_allowed,
            opportunity=lambda: _reply_check_should_reply(group_id, plaintext, load_history),
        )
    if active_triggered:
        return True
    if group_id != 0 and auto_reply_allowed:
        return await _reply_check_should_reply(group_id, plaintext, load_history)
    return False


def _get_wake_words(group_id: int) -> list[str]:
    """获取群级唤醒词；数据库有自定义值时覆盖 .env 的 NICKNAME。"""
    snapshot = current_config()
    if group_id == 0:
        return list(snapshot.BOT_NICKNAMES)
    words = GroupSettingsManager(get_engine()).get(group_id, "wake_word")
    return words or list(snapshot.BOT_NICKNAMES)
