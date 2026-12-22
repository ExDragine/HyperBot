"""统一的 HTTP 客户端管理。

使用注册表模式：各模块通过 get_http_client(name) 获取或创建客户端，
shutdown 时调用 aclose_all() 统一关闭所有客户端。
"""

from weakref import WeakSet

import httpx2
from nonebot import logger
from nonebot.drivers import Driver

HTTP_BACKEND_NAME = "httpx2"
AsyncClient = httpx2.AsyncClient
AsyncHTTPTransport = httpx2.AsyncHTTPTransport
HTTPError = httpx2.HTTPError
ConnectError = httpx2.ConnectError

_clients: dict[str, AsyncClient] = {}
_drivers: WeakSet[Driver] = WeakSet()


def register_http_shutdown(driver: Driver) -> None:
    """Register once before scheduler hooks, which shut down in reverse order."""
    if driver not in _drivers:
        driver.on_shutdown(aclose_all)
        _drivers.add(driver)


def get_http_client(name: str, *, timeout: float = 30.0) -> AsyncClient:
    """获取或创建命名的 HTTP 客户端。同名多次调用返回同一实例。"""
    if name not in _clients:
        transport = AsyncHTTPTransport(http2=True, retries=3)
        _clients[name] = AsyncClient(transport=transport, timeout=timeout)
    return _clients[name]


async def aclose_all() -> list[str]:
    """关闭所有已注册的 HTTP 客户端，返回已关闭的客户端名称列表。"""
    clients = _clients.copy()
    _clients.clear()
    closed: list[str] = []
    for name, client in clients.items():
        try:
            await client.aclose()
            closed.append(name)
        except Exception as exc:
            logger.warning(f"关闭 HTTP 客户端 '{name}' 失败: {exc}")
    if closed:
        logger.debug(f"已关闭 {len(closed)} 个 HTTP 客户端: {', '.join(closed)}")
    return closed
