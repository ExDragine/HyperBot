"""定时任务处理函数"""

import asyncio
import datetime
from importlib import import_module
from io import BytesIO

from nonebot import get_bots, logger
from nonebot.adapters.milky import Bot
from nonebot_plugin_alconna import Image, Target, Text, UniMessage
from PIL import Image as PILImage

from core.bridge.client import assistant_agent
from core.contracts.tasks import TaskRunResult
from core.infrastructure.configs import current_config
from core.infrastructure.database import EventDatabase
from core.infrastructure.http_client import HTTPError, get_http_client
from core.infrastructure.rendering.markdown_render import html_to_image, playwright_render
from core.timeutil import SHANGHAI

event_database = EventDatabase()


async def _send_to_groups(messages, group_ids, *, bot: Bot | None = None) -> TaskRunResult:
    """Count actual sends in the original message-first delivery order."""
    groups = [int(group) for group in group_ids]
    sent = set()
    count = 0
    try:
        for message in messages:
            for group in groups:
                await message.send(target=Target.group(str(group)), bot=bot)
                sent.add(group)
                count += 1
    except Exception as exc:
        logger.warning("内置任务投递中断: {}", type(exc).__name__)
        return TaskRunResult(
            status="partial" if count else "unknown", groups_sent=sorted(sent),
            messages_sent=count, output_summary=type(exc).__name__,
        )
    return TaskRunResult(groups_sent=sorted(sent), messages_sent=count)


async def apod_everyday(**kwargs):
    """NASA每日一图 - 每天19:00推送"""
    url = "https://api.nasa.gov/planetary/apod"
    snapshot = current_config()
    params = {"api_key": snapshot.NASA_API_KEY.get_secret_value()}
    client = get_http_client("task_handlers")
    response = await client.get(url, params=params)
    content = response.json()
    image = (await client.get(content["url"])).content
    intro = f"NASA每日一图\n{content['title']}\n{content['explanation']}"
    slm_reply = await assistant_agent("翻译用户给出的天文相关的内容为中文，只返回翻译结果，保留专有词汇为英文", intro)
    messages: list[UniMessage] = [
        UniMessage(Text(slm_reply or intro)),
        UniMessage(Image(raw=image)),
    ]
    return await _send_to_groups(messages, kwargs["group_ids"] if "group_ids" in kwargs else snapshot.APOD_GROUP_ID)


async def earth_now(**kwargs):
    """实时地球图 - 每天8:30、12:30、18:30推送"""
    url = "https://img.nsmc.org.cn/CLOUDIMAGE/FY4B/AGRI/GCLR/FY4B_DISK_GCLR.JPG"
    content = None
    try:
        response = await get_http_client("task_handlers").get(url)
        response.raise_for_status()
        content = await response.aread()
    except HTTPError as e:
        logger.warning("获取 Earth Now 图片失败: {}", type(e).__name__)
    if not content:
        return TaskRunResult(status="failed", reason="获取地球图片失败")

    with PILImage.open(BytesIO(content)) as image:
        resized = image.resize(
            (max(1, image.width // 4), max(1, image.height // 4)),
            PILImage.Resampling.LANCZOS,
        ).convert("RGB")
        output = BytesIO()
        resized.save(output, format="JPEG", quality=90)
        content = output.getvalue()

    messages: list[UniMessage] = [
        UniMessage(
            Text("来看看半个钟前的地球吧"),
        ),
        UniMessage(Image(raw=content)),
    ]
    return await _send_to_groups(messages, kwargs["group_ids"] if "group_ids" in kwargs else current_config().EARTH_NOW_GROUP_ID)


async def eq_usgs(**kwargs):
    """美国地震速报 - 每5分钟检测"""
    USGS_API_URL = "https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/significant_hour.geojson"
    EVENT_NAME = "eq_usgs"
    new_id = await event_database.select(EVENT_NAME)
    response = await get_http_client("task_handlers").get(USGS_API_URL)
    content: dict = response.json()

    if not content or not content.get("features"):
        logger.debug("USGS API 返回空数据或缺少 features，跳过")
        return TaskRunResult()

    data = content["features"][0]
    event_id = str(data["id"])
    properties = data["properties"]
    coordinates = data["geometry"]["coordinates"]

    if new_id != event_id:
        if not await event_database.select(EVENT_NAME):
            await event_database.insert(EVENT_NAME, event_id)
        else:
            await event_database.update(EVENT_NAME, event_id)
    else:
        logger.debug(f"USGS 地震已处理过 (event_id={event_id})，跳过")
        return TaskRunResult()
    logger.debug(f"检测到{properties['place']}发生{properties['mag']}级地震")
    detail = [
        {
            "label": "⏱️发震时间",
            "value": datetime.datetime.fromtimestamp(properties["time"] / 1000)
            .astimezone(SHANGHAI)
            .strftime("%Y-%m-%d %H:%M:%S"),
        },
        {"label": "🗺️震中位置", "value": properties["place"]},
        {"label": "🌐纬度", "value": coordinates[1]},
        {"label": "🌐经度", "value": coordinates[0]},
    ]

    if properties.get("tsunami") == 1:
        detail.append({"label": "🌊警告", "value": "可能发生海啸"})

    if properties.get("mmi"):
        detail.append({"label": "💢最大烈度", "value": f"{properties['mmi']}"})

    img = await playwright_render(
        EVENT_NAME,
        {
            "title": "USGS地震速报",
            "detail": detail,
            "latitude": coordinates[1],
            "longitude": coordinates[0],
            "magnitude": properties["mag"],
            "depth": coordinates[2],
        },
    )

    if not img:
        return TaskRunResult(status="failed", reason="地震速报渲染失败")
    return await _send_to_groups([UniMessage().image(raw=img)], kwargs["group_ids"] if "group_ids" in kwargs else current_config().EARTHQUAKE_GROUP_ID)


async def happy_new_year(**kwargs):
    """新年贺词 - 2026年2月16日23:59:59发送"""
    message = UniMessage().text("新年快乐！祝大家在新的一年里身体健康，万事如意！🎉🎊")
    accounts = [bot for bot in get_bots().values() if isinstance(bot, Bot)]
    if len(accounts) != 1:
        raise RuntimeError("无法确定新年贺词的发送账号")
    milky_bot = accounts[0]
    group_list = await milky_bot.get_group_list()
    return await _send_to_groups([message], [group.group_id for group in group_list], bot=milky_bot)


async def _send_merchant_alert(image: bytes, hit_names: str, groups) -> TaskRunResult:
    groups_sent: list[int] = []
    count = 0
    interrupted = False
    for group in groups:
        messages = [UniMessage.image(raw=image)]
        if hit_names:
            messages.insert(0, UniMessage.text(f"⚠️ 远行商人上架提醒：{hit_names} 已上架！"))
        result = await _send_to_groups(messages, [group])
        groups_sent.extend(result.groups_sent or [])
        count += result.messages_sent
        if not result:
            interrupted = True
    return TaskRunResult(
        status=("partial" if count else "unknown") if interrupted else "success",
        groups_sent=groups_sent, messages_sent=count,
    )


def _merchant_period_end(now: datetime.datetime) -> datetime.datetime | None:
    for hour in (8, 12, 16, 20):
        if hour <= now.hour < hour + 4:
            start = now.replace(hour=hour, minute=0, second=0, microsecond=0)
            return start + datetime.timedelta(hours=4)
    return None


async def nrc_merchant_alert(**kwargs):
    """远行商人商品提醒推送 - 每天8:10、12:10、16:10、20:10触发首次访问。

    每个时段（4小时）内若两个 API 均返回无效商品数据，每30分钟重试直至时段结束。
    首次判定双 API 均无效时向配置群发送失联提示，后续重试失败静默。
    """
    groups = kwargs["group_ids"] if "group_ids" in kwargs else current_config().NRC_MERCHANT_GROUP_ID
    merchant = import_module("skills.nrc-game.tools.NRCmerchant_current")

    now = datetime.datetime.now(SHANGHAI)

    period_end = _merchant_period_end(now)
    if period_end is None:
        logger.debug(f"NRC 商人提醒：当前时间 {now.strftime('%H:%M')} 不在任何推送时段内")
        return TaskRunResult()

    first_failure_notified = False

    while True:
        now = datetime.datetime.now(SHANGHAI)
        if now >= period_end:
            logger.debug(f"NRC 商人提醒：已超出时段 {period_end.strftime('%H:%M')}，停止重试")
            break

        data, source = await merchant.fetch_merchant_data_with_fallback()

        if data and data.get("items"):
            items = data.get("items", [])
            hits = [item for item in items if item.get("name") in merchant.ALERT_TARGET_ITEMS]
            hit_names = "、".join(item["name"] for item in hits) if hits else ""

            html = merchant._render_html(data)
            css = merchant._load_css()
            image = await html_to_image(html, css=css, width=480)

            result = await _send_merchant_alert(image, hit_names, groups)
            result.output_summary = f"nrc_merchant_alert [{source}] → {hit_names or '无目标'} ({result.groups_sent})"
            return result

        if not first_failure_notified:
            first_failure_notified = True
            for group in groups:
                try:
                    await UniMessage.text("😭当前已和远行商人失去链接").send(target=Target.group(str(group)))
                except Exception as e:
                    logger.error(f"NRC 商人失联消息推送到群 {group} 失败: {e}")

        next_retry = datetime.datetime.now(SHANGHAI) + datetime.timedelta(minutes=30)
        if next_retry >= period_end:
            logger.debug(
                f"NRC 商人提醒：下次重试 {next_retry.strftime('%H:%M')} 超出时段 {period_end.strftime('%H:%M')}，停止"
            )
            break

        logger.info(
            f"NRC 商人提醒：30分钟后重试 "
            f"(当前 {datetime.datetime.now(SHANGHAI).strftime('%H:%M:%S')}, 时段结束 {period_end.strftime('%H:%M')})"
        )
        await asyncio.sleep(30 * 60)
    return TaskRunResult(status="failed", reason="本时段未能获取商人数据")
