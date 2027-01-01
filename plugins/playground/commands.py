# ruff: noqa: E402

import time
from typing import Annotated

from nonebot import on_command, on_notice, require
from nonebot.adapters.milky.bot import Bot
from nonebot.adapters.milky.event import FriendNudgeEvent, GroupNudgeEvent, MessageEvent
from nonebot.adapters.milky.message import Message
from nonebot.params import CommandArg

require("nonebot_plugin_alconna")

from core.adapters.milky.alconna import UniMessage
from core.adapters.milky.message import download_media, message_extract
from core.bootstrap.services import bot_config
from core.infrastructure.media.media_access import MEDIA_ACCESS_DENIED, has_media_permission
from core.infrastructure.media.paint_service import PaintRateLimiter, paint
from core.infrastructure.media.video_service import generate_video

PAINT_COMMAND = "paint"
PAINT_ALIASES = ("画图", "绘图")
VIDEO_COMMAND = "video"
VIDEO_ALIASES = ("视频", "生成视频")


async def _is_nudge(event) -> bool:
    return isinstance(event, (FriendNudgeEvent, GroupNudgeEvent))


notice = on_notice(rule=_is_nudge, priority=0, block=True)
paint_entry = on_command(PAINT_COMMAND, priority=3, block=True, aliases=set(PAINT_ALIASES))
video_entry = on_command(VIDEO_COMMAND, priority=3, block=True, aliases=set(VIDEO_ALIASES))

paint_rate_limiter = PaintRateLimiter()
video_rate_limiter = PaintRateLimiter()


@notice.handle()
async def handle_notice(bot: Bot, event: FriendNudgeEvent | GroupNudgeEvent):
    if isinstance(event, FriendNudgeEvent):
        is_self_send = event.data.is_self_send
        is_self_receive = event.data.is_self_receive
        if not is_self_send and is_self_receive:
            await bot.send_friend_nudge(user_id=event.data.user_id)
    elif isinstance(event, GroupNudgeEvent):
        sender_id = event.data.sender_id
        receiver_id = event.data.receiver_id
        if sender_id != event.self_id and receiver_id == event.self_id:
            await bot.send_group_nudge(group_id=event.data.group_id, user_id=sender_id)


def _has_media_permission(event: MessageEvent) -> bool:
    user_id = event.get_user_id()
    group_id = event.data.group.group_id if event.data.group else None
    return has_media_permission(user_id, group_id, policy=bot_config())


@paint_entry.handle()
async def handle_paint_entry(event: MessageEvent, arguments: Annotated[Message, CommandArg()]):
    snapshot = bot_config()
    if snapshot.PAINT_MODULE_ENABLED is False:
        await UniMessage.text("绘画功能未启用").send()
        return
    if not _has_media_permission(event):
        await UniMessage.text(MEDIA_ACCESS_DENIED).send()
        return

    prompt = arguments.extract_plain_text().strip()
    if not prompt:
        await UniMessage.text("用法: /paint <提示词>，可附带图片进行编辑").send()
        return

    rate_limit = paint_rate_limiter.check(
        event.get_user_id(),
        now=time.time(),
        max_requests=snapshot.PAINT_RATE_LIMIT_MAX_REQUESTS,
        window_seconds=snapshot.PAINT_RATE_LIMIT_WINDOW_SECONDS,
    )
    if not rate_limit.allowed:
        await UniMessage.text(f"画得太快了，{rate_limit.retry_after_seconds} 秒后再试吧").send()
        return

    _, image_items, audio_items, video_items = await message_extract(event.data.segments)
    images, _audio, _videos = await download_media(image_items, audio_items, video_items)
    image = await paint(prompt, images)
    if not image:
        await UniMessage.text("图片生成失败").send()
        return
    await UniMessage.image(raw=image).send()


@video_entry.handle()
async def handle_video_entry(event: MessageEvent, arguments: Annotated[Message, CommandArg()]):
    snapshot = bot_config()
    if snapshot.VIDEO_MODULE_ENABLED is False:
        await UniMessage.text("视频功能没开").send()
        return
    if not _has_media_permission(event):
        await UniMessage.text(MEDIA_ACCESS_DENIED).send()
        return

    prompt = arguments.extract_plain_text().strip()
    if not prompt:
        await UniMessage.text("用法: /video <提示词>，可附带图片或视频作为输入").send()
        return

    rate_limit = video_rate_limiter.check(
        event.get_user_id(),
        now=time.time(),
        max_requests=snapshot.VIDEO_RATE_LIMIT_MAX_REQUESTS,
        window_seconds=snapshot.VIDEO_RATE_LIMIT_WINDOW_SECONDS,
    )
    if not rate_limit.allowed:
        await UniMessage.text(f"视频生成得太快了，{rate_limit.retry_after_seconds} 秒后再试吧").send()
        return

    _, image_items, audio_items, video_items = await message_extract(event.data.segments)
    images, _audio, videos = await download_media(image_items, audio_items, video_items)
    if videos:
        generated = await generate_video(prompt, video=videos[-1])
    elif images:
        generated = await generate_video(prompt, image=images[-1])
    else:
        generated = await generate_video(prompt)

    if generated is None:
        await UniMessage.text("视频生成失败了").send()
        return
    if raw := getattr(generated, "raw", None):
        await UniMessage.video(raw=raw).send()
        return
    if url := getattr(generated, "url", None):
        await UniMessage.video(url=url).send()
        return
    await UniMessage.text("视频生成失败了").send()
