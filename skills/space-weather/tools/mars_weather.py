from core.capabilities.tool_registry import LocalQuery, ToolFailure
from core.infrastructure.http_client import get_http_client

NASA_WEATHER_URL = "https://mars.nasa.gov/rss/api/?feed=weather&category=msl&feedtype=json"


async def mars_weather() -> str:
    """
    获取火星天气
    Returns:
        火星天气
    """
    try:
        resp = await get_http_client("weather").get(NASA_WEATHER_URL)
        resp.raise_for_status()
        data = resp.json()
        return f"火星天气: {data['descriptions']}"
    except Exception as e:
        return ToolFailure("❌ 火星天气失败", cause=e)


_mars_weather = LocalQuery(mars_weather)
