"""The static VEP parameter reference shared by group and private QQ commands."""

from nonebot import on_command

from core.adapters.milky.command_cards import CardRow, card_page, send_card_page
from core.infrastructure.rendering.markdown_render import surface_to_image

vehelp_cmd = on_command("vehelp", priority=2, block=True, aliases={"专业模式", "vep菜单"})

VEP_PARAMETERS = (
    CardRow("观察模式", "1 大气 · 2 海洋 · 3 大气化学 · 4 颗粒物 · 5 空间天气 · 6 生物"),
    CardRow("高度（hPa）", "0 地表 · 1 10 · 2 70 · 3 250 · 4 500 · 5 700 · 6 850 · 7 1000"),
    CardRow("动画", "1 风 · 2 洋流 · 3 波浪"),
    CardRow(
        "大气叠加层",
        "0 无 · 1 风 · 2 温度 · 3 相对湿度 · 4 露点 · 5 湿球温度 · 6 3HPA · 7 CAPE · 8 水汽含量 · 9 云中总水量 · 10 MSLP · 11 体感温度 · 12 UVI · 13 WPD",
    ),
    CardRow("海洋叠加层", "0 无 · 1 洋流 · 2 波峰周期 · 3 浪高 · 4 海面温度 · 5 海温偏差值 · 6 珊瑚白化"),
    CardRow("大气化学叠加层", "1 COsc · 2 CO2sc · 3 SO2sm · 4 NO2"),
    CardRow("颗粒物叠加层", "1 尘埃消光 · 2 PM1 · 3 PM2.5 · 4 PM10 · 5 OMaot · 6 SO4ex"),
    CardRow("空间天气叠加层", "1 极光"),
    CardRow("生物叠加层", "0 无 · 1 珊瑚白化。仅生物模式需选注释，0 无，1 火点。"),
    CardRow(
        "投影",
        "1 正射投影 · 2 等距圆柱 · 3 等距圆锥 · 4 亚特兰蒂斯 · 5 帕特森投影 · 6 立体投影 · 7 沃特曼蝴蝶 · 8 温克尔Ⅲ",
    ),
    CardRow(
        "位置、缩放和时间",
        "依次填入经度、纬度、zoom 和时间。zoom 越高越近。时间用 YYYYMMDD.HHMM，0 表示当前；末尾加 animoff 暂停播放。",
    ),
    CardRow(
        "示例",
        "vep 1,0,1,11,1,114.15,24.87,1850,20261001.1200,animoff\n大气、地表、风、体感温度、正射投影，东经 114.15°、北纬 24.87°，缩放 1850，2026 年 10 月 1 日 12:00，暂停播放。",
    ),
)

_vep_menu_cache: bytes | None = None


async def _get_vep_menu(surface) -> bytes | None:
    global _vep_menu_cache
    if _vep_menu_cache is None:
        _vep_menu_cache = await surface_to_image(surface)
    return _vep_menu_cache


@vehelp_cmd.handle()
async def handle_vehelp():
    surface = card_page("VE 专业模式参数", VEP_PARAMETERS, description="使用 vep 加参数编号，各参数之间用逗号分隔。")
    await send_card_page(surface, render=_get_vep_menu)
