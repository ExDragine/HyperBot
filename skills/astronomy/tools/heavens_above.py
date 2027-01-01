from core.capabilities.tool_registry import ToolFailure, ToolResult, tool
from core.infrastructure.http_client import get_http_client
from core.media import media_artifact


@tool
async def station_location(name) -> ToolResult:
    """
    获取空间站位置图像

    Args:
        name: 空间站名称

    Returns:
        空间站位置图像
    """
    stations = {"国际空间站": 25544, "天宫": 48274}
    ENDPOINT = (
        f"https://www.heavens-above.com/orbitdisplay.aspx?icon=default&width=300&height=300&satid={stations[name]}"
    )
    content = (await get_http_client("heavens_above").get(ENDPOINT)).content
    if content:
        return ToolResult("空间站位置获取成功", media_artifact("image", content))
    return ToolResult(ToolFailure("空间站位置获取失败"), None)
