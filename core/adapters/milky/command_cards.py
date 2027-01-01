"""Build QQ command replies from literal fields and deliver them in the current matcher."""

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from itertools import batched

from core.infrastructure.rendering.markdown_render import surface_to_image
from core.infrastructure.rendering.message_surface import MessageSurface

ROWS_PER_PAGE = 20


@dataclass(frozen=True, slots=True)
class CardRow:
    title: str
    description: str = ""
    meta: str = ""


def card_page(title: str, rows: Sequence[CardRow], *, description: str = "") -> MessageSurface:
    surface = MessageSurface()
    items = [
        surface.add("Item", {"title": row.title, "meta": row.meta, "description": row.description}) for row in rows
    ]
    card = surface.add("Card", {"children": items, "variant": "outline"})
    surface.add("Document", {"title": title, "description": description, "children": [card]}, root=True)
    return surface


async def send_card_page(
    surface: MessageSurface, *, render: Callable[[MessageSurface], Awaitable[bytes | None]] | None = None
) -> None:
    from nonebot import logger

    from core.adapters.milky.alconna import UniMessage

    try:
        image = await (render or surface_to_image)(surface)
    except Exception as exc:
        logger.warning("命令卡片渲染失败，使用纯文本：{}", type(exc).__name__)
        image = None
    message = UniMessage.image(raw=image) if image else UniMessage.text(surface.text())
    await message.send()


async def send_command_card(title: str, rows: Sequence[CardRow], *, description: str = "") -> None:
    pages = (len(rows) + ROWS_PER_PAGE - 1) // ROWS_PER_PAGE
    for page, records in enumerate(batched(rows, ROWS_PER_PAGE, strict=False), start=1):
        caption = description
        if pages > 1:
            caption = "\n".join(filter(None, (description, f"第 {page}/{pages} 页")))
        await send_card_page(card_page(title, records, description=caption))
