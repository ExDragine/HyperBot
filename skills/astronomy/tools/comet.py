from core.capabilities.tool_registry import LocalQuery, ToolFailure
from core.infrastructure.http_client import get_http_client

_COMET_BASE = "https://cobs.si/api"


async def comet_information(name: str) -> str:
    """
    获取彗星信息。
    Args:
        name: 彗星名称
    Returns:
        彗星信息
    """
    try:
        resp = await get_http_client("comet").get(f"{_COMET_BASE}/comet.api", params={"des": name})
        resp.raise_for_status()
        data = resp.json()
        obj = data["object"]
        return f"彗星 {obj['fullname']} 亮度 {obj['current_mag']}"
    except Exception as e:
        return ToolFailure("❌ 彗星信息失败", cause=e)


async def comet_list(cur_mag: int = 15) -> str:
    """
    获取彗星列表。
    Args:
        cur_mag: 星等亮度（默认 15）
    Returns:
        彗星列表
    """
    try:
        resp = await get_http_client("comet").get(f"{_COMET_BASE}/comet_list.api", params={"cur-mag": cur_mag})
        resp.raise_for_status()
        objs = resp.json().get("objects", [])
        return "\n".join(o["fullname"] for o in objs)
    except Exception as e:
        return ToolFailure("❌ 彗星列表失败", cause=e)


_comet_information = LocalQuery(comet_information)
_comet_list = LocalQuery(comet_list)
