# ruff: noqa: S101

from unittest.mock import Mock

import pytest


def test_http_client_uses_httpx2_backend_and_exports_compatibility_types():
    """HTTP 后端切到 httpx2，但业务侧只依赖本地兼容导出。"""
    from core.infrastructure import http_client as registry

    assert registry.HTTP_BACKEND_NAME == "httpx2"
    assert registry.AsyncClient.__module__.startswith("httpx2")
    assert registry.AsyncHTTPTransport.__module__.startswith("httpx2")
    assert registry.HTTPError.__module__.startswith("httpx2")
    assert registry.ConnectError.__module__.startswith("httpx2")


@pytest.mark.parametrize(
    ("skill", "module_name"),
    [
        ("astronomy", "heavens_above"),
        ("weather-hazards", "satellite"),
        ("space-weather", "space_weather"),
        ("space-weather", "mars_weather"),
        ("astronomy", "rocket"),
    ],
)
def test_tool_import_defers_http_client_creation(load_tool_module, skill, module_name, monkeypatch):
    from core.infrastructure import http_client as registry

    monkeypatch.setattr(registry, "_clients", {})
    mod = load_tool_module(module_name, skill=skill)
    assert mod.get_http_client is registry.get_http_client
    assert not registry._clients


def test_deepseek_balance_client_uses_registry():
    from core.infrastructure.http_client import get_http_client
    from core.providers.deepseek import balance

    assert balance.get_http_client is get_http_client


@pytest.mark.asyncio
async def test_http_client_aclose_all_unifies_lifecycle(monkeypatch):
    """验证 aclose_all() 统一关闭所有注册客户端。"""
    from core.infrastructure import http_client as registry

    monkeypatch.setattr(registry, "_clients", {})

    client_a = registry.get_http_client("test_a")
    client_b = registry.get_http_client("test_b")
    assert client_a is registry.get_http_client("test_a")
    assert client_b is registry.get_http_client("test_b")

    closed = await registry.aclose_all()
    assert "test_a" in closed
    assert "test_b" in closed
    assert len(registry._clients) == 0

    assert await registry.aclose_all() == []
    replacement = registry.get_http_client("test_a")
    assert replacement is not client_a
    assert await registry.aclose_all() == ["test_a"]
    assert replacement.is_closed

def test_shared_shutdown_is_registered_once_per_driver():
    from core.infrastructure import http_client as registry

    first, second = Mock(), Mock()
    registry.register_http_shutdown(first)
    registry.register_http_shutdown(first)
    registry.register_http_shutdown(second)
    for driver in (first, second):
        driver.on_shutdown.assert_called_once_with(registry.aclose_all)
