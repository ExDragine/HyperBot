"""NRC 活动日历图片获取工具。

使用 Playwright 打开 rocom.qq.com，点击"活动日历"导航项，
从页面 DOM 中提取活动日历图片链接，下载到内存后返回。
"""

import logging

from core.capabilities.tool_registry import ToolFailure, ToolResult, tool
from core.infrastructure.http_client import get_http_client
from core.infrastructure.rendering.markdown_render import _get_browser
from core.media import media_artifact

logger = logging.getLogger(__name__)

TARGET_URL = "https://rocom.qq.com/"
CALENDAR_DATA_INDEX = "4"
NAV_SELECTOR = f'a.nav-item[data-index="{CALENDAR_DATA_INDEX}"]'


@tool
async def get_nrc_event_calendar() -> ToolResult:
    """获取洛克王国 NRC 活动日历图片。

    触发关键词：活动日历、NRC活动、活动排期、rocom活动、近期活动、洛克王国活动

    Returns:
        ToolResult: (文字描述, 活动日历图片)
    """
    browser = await _get_browser()
    page = await browser.new_page(viewport={"width": 1920, "height": 1080})

    try:
        await page.goto(TARGET_URL, wait_until="networkidle", timeout=30000)
        logger.info("NRC 活动日历：已打开 %s", TARGET_URL)

        nav_item = await page.wait_for_selector(NAV_SELECTOR, timeout=10000)
        if nav_item is None:
            return ToolResult(ToolFailure("未找到活动日历导航项，页面结构可能已变更"), None)

        await nav_item.click()
        logger.info("NRC 活动日历：已点击活动日历导航项")

        await page.wait_for_timeout(2000)
        await page.wait_for_load_state("networkidle", timeout=15000)

        section_class = f".part-{CALENDAR_DATA_INDEX}"
        image_selector = f"{section_class} img.picture-inner"

        img_element = await page.wait_for_selector(image_selector, timeout=10000)
        if img_element is None:
            return ToolResult(ToolFailure("未找到活动日历图片，页面结构可能已变更"), None)

        image_url = await img_element.get_attribute("src")
        if not image_url:
            return ToolResult(ToolFailure("活动日历图片缺少 src 属性"), None)

        if image_url.startswith("//"):
            image_url = "https:" + image_url

        logger.info("NRC 活动日历图片链接: %s", image_url)

        resp = await get_http_client("nrc_event_calendar").get(image_url)
        resp.raise_for_status()
        image_bytes = resp.content

        logger.info("NRC 活动日历图片已下载，大小: %.1f KB", len(image_bytes) / 1024)

        return ToolResult("NRC 活动日历", media_artifact("image", image_bytes))

    except Exception as e:
        logger.error(f"NRC 活动日历获取失败: {e}")
        return ToolResult(ToolFailure("获取活动日历失败，请稍后再试。"), None)

    finally:
        await page.close()
