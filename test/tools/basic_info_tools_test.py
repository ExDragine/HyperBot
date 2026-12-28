# ruff: noqa: S101

import importlib
import importlib.util
import json
import sys
import types
from pathlib import Path
from typing import Any, cast

import pytest

from utils.agent_context import AgentContext
from utils.agent_protocol import ConversationRef
from utils.ens_gate import _ens_prefix
from utils.http_client import ConnectError
from utils.providers.deepseek import balance
from utils.providers.deepseek.tools import balance as balance_tool


@pytest.fixture
def balance_owner(monkeypatch):
    from nonebot import get_driver

    from utils.agents.private_turn import PrivateChatRun
    from utils.agents.qq_turn import bind_turn

    monkeypatch.setattr(get_driver().config, "superusers", {"42"})
    with bind_turn(PrivateChatRun("42")):
        yield AgentContext("42", conversation=ConversationRef("qq", "1", "private", "42"))


@pytest.mark.asyncio
async def test_deepseek_balance_tool_formats_balance(monkeypatch, balance_owner):
    mod = balance_tool
    monkeypatch.setattr(mod, "get_provider_profile", lambda _name: {"api_key": "sk-test", "base_url": ""})

    captured = {}

    class DummyResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "is_available": True,
                "balance_infos": [
                    {
                        "currency": "CNY",
                        "total_balance": "110.00",
                        "granted_balance": "10.00",
                        "topped_up_balance": "100.00",
                    }
                ],
            }

    class DummyClient:
        async def get(self, url, headers):
            captured["url"] = url
            captured["headers"] = headers
            return DummyResponse()

    monkeypatch.setattr(balance, "get_http_client", lambda _name: DummyClient())

    result = await mod.get_deepseek_api_balance(context=balance_owner)

    assert captured["url"] == "https://api.deepseek.com/user/balance"
    assert captured["headers"] == {"Authorization": "Bearer sk-test"}
    assert "DeepSeek API 余额：可用" in result
    assert "- CNY 总余额 110.00，赠金 10.00，充值 100.00" in result


@pytest.mark.asyncio
async def test_deepseek_balance_tool_reports_missing_key(monkeypatch, balance_owner):
    mod = balance_tool
    monkeypatch.setattr(mod, "get_provider_profile", lambda _name: {"api_key": "", "base_url": ""})

    result = await mod.get_deepseek_api_balance(context=balance_owner)

    assert result == "未配置 DeepSeek API Key：请在 env.toml 的 [providers.deepseek].api_key 中填写。"


@pytest.mark.asyncio
async def test_deepseek_balance_tool_normalizes_configured_base_url(monkeypatch, balance_owner):
    mod = balance_tool
    monkeypatch.setattr(
        mod,
        "get_provider_profile",
        lambda _name: {"api_key": "sk-test", "base_url": "https://api.deepseek.com/v1"},
    )

    captured = {}

    class DummyResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"is_available": False, "balance_infos": []}

    class DummyClient:
        async def get(self, url, headers):
            captured["url"] = url
            return DummyResponse()

    monkeypatch.setattr(balance, "get_http_client", lambda _name: DummyClient())

    result = await mod.get_deepseek_api_balance(context=balance_owner)

    assert captured["url"] == "https://api.deepseek.com/user/balance"
    assert result == "DeepSeek API 余额：不可用\n余额明细：无"


@pytest.mark.asyncio
async def test_deepseek_balance_tool_reports_http_error(monkeypatch, balance_owner):
    mod = balance_tool
    monkeypatch.setattr(mod, "get_provider_profile", lambda _name: {"api_key": "sk-test", "base_url": ""})

    class DummyClient:
        async def get(self, url, headers):
            raise ConnectError("network down")

    monkeypatch.setattr(balance, "get_http_client", lambda _name: DummyClient())

    result = await mod.get_deepseek_api_balance(context=balance_owner)

    assert result == "获取 DeepSeek API 余额失败: network down"


async def discover(mod):
    entries = await mod._native_entries(set())
    return [t.name for _, tools in entries for t in tools]


@pytest.mark.asyncio
async def test_mcp_discovery_skips_failed_server(load_tool_module, monkeypatch, caplog):
    Path("mcp.json").write_text(
        json.dumps(
            {
                "healthy": {"url": "https://healthy.example/mcp", "transport": "http"},
                "broken": {"url": "https://broken.example/mcp", "transport": "http"},
            }
        ),
        encoding="utf-8",
    )

    calls = []

    class DummyClient:
        def __init__(self, entry):
            self.url = entry["url"]

        async def list_tools(self):
            calls.append(self.url)
            if "broken" in self.url:
                raise RuntimeError("connection closed")
            return [types.SimpleNamespace(name=name) for name in ("a", "b")]

    adapter_module = types.ModuleType("utils.mcp")
    adapter_module.__dict__["build_mcp_toolset"] = DummyClient
    monkeypatch.setitem(sys.modules, "utils.mcp", adapter_module)
    mod = load_tool_module("mcp_client")
    tools = await discover(mod)

    assert tools == ["a", "b"]
    assert calls == ["https://healthy.example/mcp", "https://broken.example/mcp"]
    assert await discover(mod) == tools
    assert len(calls) == 2
    assert "MCP 服务 'broken' 发现失败: RuntimeError" in caplog.text
    Path("mcp.json").write_text(json.dumps({"healthy": {"url": "https://rotated.example/mcp"}}), encoding="utf-8")
    assert await discover(mod) == []
    assert len(calls) == 2


def test_mcp_example_only_uses_http_endpoints():
    example_path = Path(__file__).resolve().parents[2] / "mcp.json.example"
    config = json.loads(example_path.read_text(encoding="utf-8"))

    assert config
    for entry in config.values():
        assert entry["transport"] in {"http", "streamable_http"}
        assert entry["url"].startswith(("http://", "https://"))
        assert not {"command", "args", "env"} & entry.keys()


@pytest.fixture
def tools_package(monkeypatch):
    """Load the real registry independently of any shared 'tools' stub."""
    tools_dir = Path(__file__).resolve().parents[2] / "tools"
    spec = importlib.util.spec_from_file_location(
        "test_tools_grouping_pkg",
        tools_dir / "__init__.py",
        submodule_search_locations=[str(tools_dir)],
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


@pytest.mark.asyncio
async def test_module_tools_keeps_domain_tools_in_skills(monkeypatch, tools_package):
    from utils.tool_registry import ToolResult, ToolSpec

    def make_tool(name):
        def run():
            pass
        if name in {"get_static_china_radar", "aurora_live"}:
            run.__annotations__["return"] = ToolResult
        run.__name__ = name
        return ToolSpec(run)

    module = tools_package
    package_name = module.__name__
    tools_dir = Path(module.__file__).parent
    fake_modules = {
        "adapter": types.SimpleNamespace(send_image=make_tool("send_image")),
        "milky_file": types.SimpleNamespace(upload_group_file=make_tool("upload_group_file")),
        "milky_friend": types.SimpleNamespace(send_friend_nudge=make_tool("send_friend_nudge")),
        "milky_group": types.SimpleNamespace(set_group_name=make_tool("set_group_name")),
        "milky_message": types.SimpleNamespace(get_message=make_tool("get_message")),
        "milky_system": types.SimpleNamespace(get_login_info=make_tool("get_login_info")),
        "deepseek_search": types.SimpleNamespace(
            search=make_tool("deepseek_web_search"),
            fetch=make_tool("deepseek_web_fetch"),
        ),
        "aurora": types.SimpleNamespace(aurora_live=make_tool("aurora_live")),
        "ens_normal": types.SimpleNamespace(ens_normal=make_tool("ens_normal")),
        "ens_professional": types.SimpleNamespace(ens_professional=make_tool("ens_professional")),
        "NRCevent_calendar": types.SimpleNamespace(calendar=make_tool("get_nrc_event_calendar")),
        "webpage_screenshot": types.SimpleNamespace(capture=make_tool("webpage_screenshot")),
        "satellite": types.SimpleNamespace(
            get_fy4b_satellite_image=make_tool("get_fy4b_satellite_image"),
        ),
        "earthquake": types.SimpleNamespace(
            get_china_earthquake=make_tool("get_china_earthquake"),
            get_usgs_significant_earthquakes=make_tool("get_usgs_significant_earthquakes"),
        ),
        "radar": types.SimpleNamespace(
            get_available_china_radar_areas=make_tool("get_available_china_radar_areas"),
            get_static_china_radar=make_tool("get_static_china_radar"),
        ),
        "paint": types.SimpleNamespace(get_paint=make_tool("get_paint")),
        "video": types.SimpleNamespace(get_video=make_tool("get_video")),
        "memory": types.SimpleNamespace(
            get_recent_conversation=make_tool("get_recent_conversation"),
            search_messages=make_tool("search_messages"),
            get_history_messages=make_tool("get_history_messages"),
        ),
        "iching": types.SimpleNamespace(iching_divination=make_tool("iching_divination")),
        "unknown_local": types.SimpleNamespace(mystery_tool=make_tool("mystery_tool")),
    }

    skill_modules = {
        "divination": {"iching": fake_modules.pop("iching")},
        "ens-weather": {name: fake_modules.pop(name) for name in ("ens_normal", "ens_professional")},
        "nrc-game": {"NRCevent_calendar": fake_modules.pop("NRCevent_calendar")},
        "space-weather": {"aurora": fake_modules.pop("aurora")},
        "weather-hazards": {name: fake_modules.pop(name) for name in ("earthquake", "radar", "satellite")},
    }

    def fake_iter_modules(paths):
        directory = Path(paths[0])
        modules = fake_modules if directory == tools_dir else skill_modules.get(directory.parent.name, {})
        return [types.SimpleNamespace(name=name) for name in modules]

    original_import_module = importlib.import_module

    def fake_import_module(name, package=None):
        if package == package_name and name.startswith("."):
            return fake_modules[name[1:]]
        if name.startswith("skills."):
            _, skill, _, module = name.split(".")
            return skill_modules[skill][module]
        return original_import_module(name, package)

    monkeypatch.setattr("pkgutil.iter_modules", fake_iter_modules)
    monkeypatch.setattr(importlib, "import_module", fake_import_module)

    monkeypatch.setattr(module, "provider_tools", lambda **_kwargs: (
        (make_tool("get_deepseek_api_balance"), True),
        (make_tool("deepseek_ocr"), False),
    ))
    monkeypatch.setattr(module, "deepseek_search_available", lambda: True)
    assert module.agent_tools.direct_tools

    direct_names = {tool.name for tool in module.agent_tools.direct_tools}
    assert direct_names == {
        "send_image", "upload_group_file", "send_friend_nudge", "set_group_name",
        "get_message", "get_login_info", "deepseek_web_search", "deepseek_web_fetch",
        "get_deepseek_api_balance", "deepseek_ocr",
        "get_paint", "get_video", "get_recent_conversation", "search_messages",
        "get_history_messages", "mystery_tool",
    }
    skill_names = {
        "aurora_live", "get_fy4b_satellite_image",
        "get_static_china_radar", "get_china_earthquake", "get_usgs_significant_earthquakes",
        "get_available_china_radar_areas", "iching_divination", "ens_normal",
        "get_nrc_event_calendar",
    }
    assert {tool.name for tool in module.agent_tools.skill_tools} == skill_names
    common = module.standalone_tools()
    assert {tool.name for tool in common.direct_tools} == {
        "get_paint", "get_video", "deepseek_web_search", "deepseek_web_fetch", "mystery_tool",
    }
    assert {tool.name for tool in common.skill_tools} == skill_names
    assert {tool.name for tool in common.direct_tools_for(frozenset({"qq:tools"}))} == {
        tool.name for tool in common.direct_tools
    }
    assert {tool.name for tool in module.agent_tools.direct_tools} == direct_names
    token = _ens_prefix.set("vep")
    try:
        assert {tool.name for tool in module.agent_tools.skill_tools} == skill_names | {"ens_professional"}
    finally:
        _ens_prefix.reset(token)
    assert {tool.name for tool in module.agent_tools.restricted_tools} == {"webpage_screenshot"}
    registry = module.agent_tools
    assert {tool.name for tool in registry.direct_tools if registry.is_read_only_tool(tool)} == {
        "get_message", "get_login_info", "deepseek_web_search", "deepseek_web_fetch",
        "get_deepseek_api_balance",
        "get_recent_conversation", "search_messages", "get_history_messages",
    }
    assert {tool.name for tool in registry.skill_tools if registry.is_read_only_tool(tool)} == {
        "get_china_earthquake", "get_usgs_significant_earthquakes",
        "get_available_china_radar_areas", "iching_divination",
    }
    assert not registry.is_read_only_tool(make_tool("get_china_earthquake"))
    assert not registry.is_read_only_tool(make_tool("get_history_messages"))

    message_tools = {tool.name for tool in registry.direct_tools_for(frozenset({"qq:message"}))}
    assert "send_image" in message_tools
    assert "get_message" in message_tools
    assert "set_group_name" not in message_tools
    assert "upload_group_file" not in message_tools
    assert "mystery_tool" in message_tools
    assert {tool.name for tool in registry.direct_tools_for(frozenset())} == {
        tool.name for tool in registry.direct_tools
    }


    monkeypatch.setattr(module, "deepseek_search_available", lambda: False)
    assert not {"deepseek_web_search", "deepseek_web_fetch"} & {tool.name for tool in registry.direct_tools}
    assert "get_message" in {tool.name for tool in registry.direct_tools}
    monkeypatch.setattr(module, "deepseek_search_available", lambda: True)
    assert "deepseek_web_search" in {tool.name for tool in registry.direct_tools}


def test_native_query_requires_a_text_return_schema():
    from utils.tool_registry import LocalQuery, ToolResult

    async def image() -> ToolResult:
        return ToolResult("image ready", object())

    with pytest.raises(TypeError, match="text return type"):
        LocalQuery(cast(Any, image))


def test_text_schema_does_not_grant_read_access_to_artifact_tools(monkeypatch, tools_package):
    from utils.tool_registry import LocalQuery

    async def query() -> str:
        return "text"

    groups = {"main": [], "skills": [], "restricted": []}
    metadata = {}
    for skill, module, names in (
        ("space-weather", "space_weather", (
            "geospace", "noaa_enlil_predict", "solar_image", "goes_suvi", "sunspot", "swpc_page", "planets_weather",
        )),
        ("weather-hazards", "radar", ("get_static_china_radar",)),
        (None, "scheduled_task", ("list_my_scheduled_tasks",)),
    ):
        group = "skills" if skill else "main"
        for name in names:
            groups[group].append(LocalQuery(query, name=name))
            metadata[name] = {"group": group, "module": module, "skill": skill}

    monkeypatch.setattr(tools_package, "_discover_tools", lambda **_options: (groups, metadata))
    registry = tools_package.ModuleTools()
    for item in (*groups["main"], *groups["skills"]):
        assert not registry.is_read_only_tool(item), item.name


@pytest.mark.asyncio
async def test_mcp_discovery_retries_failed_servers_after_backoff(load_tool_module, monkeypatch):
    calls = []
    recovered = False

    class Adapter:
        def __init__(self, entry):
            self.name = entry["url"]

        async def list_tools(self):
            calls.append(self.name)
            if self.name == "broken" and not recovered:
                raise ConnectionError("temporary")
            return [types.SimpleNamespace(name=self.name)]

    adapter_module = types.ModuleType("utils.mcp")
    adapter_module.__dict__["build_mcp_toolset"] = Adapter
    monkeypatch.setitem(sys.modules, "utils.mcp", adapter_module)
    mod = load_tool_module("mcp_client")
    monkeypatch.setattr(mod, "_load_and_validate", lambda: {
        name: {"transport": "http", "url": name} for name in ("healthy", "broken")
    })
    clock = [100.0]
    monkeypatch.setattr(mod, "time", types.SimpleNamespace(monotonic=lambda: clock[0]))

    first = await discover(mod)
    assert first == ["healthy"]
    assert await discover(mod) == first
    assert calls == ["healthy", "broken"]
    clock[0] = 160.0
    assert await discover(mod) == first
    assert calls == ["healthy", "broken", "broken"]
    recovered = True
    clock[0] = 219.0
    assert await discover(mod) == first
    clock[0] = 220.0
    tools = await discover(mod)
    assert tools == ["healthy", "broken"]
    assert await discover(mod) == tools
    assert calls == ["healthy", "broken", "broken", "broken"]


def test_mcp_config_accepts_string_auth_headers(load_tool_module, monkeypatch):
    mod = load_tool_module("mcp_client")
    mod._validate_mcp_config({"exa": {
        "transport": "http", "url": "https://example.com/mcp",
        "headers": {"Authorization": "Bearer test-only"},
    }})


@pytest.mark.parametrize("entry,valid", [
    ({"url": "http://127.0.0.1:8000/mcp"}, True),
    ({"url": "https://example.com/mcp", "transport": "streamable_http"}, True),
    ({"url": "https://example.com/mcp", "transport": "sse"}, False),
    ({"transport": "stdio", "command": "uvx", "args": ["mcp-server-time"]}, False),
    ({"url": "https://example.com/mcp", "command": "python"}, False),
    ({"url": "https://example.com/mcp", "env": {}}, False),
    ({"transport": "http"}, False),
    ({"url": ""}, False),
    ({"url": "file:///tmp/server"}, False),
    ({"url": "https:///mcp"}, False),
    ({"url": "https://bad host/mcp"}, False),
    ({"url": "https://example.com:invalid/mcp"}, False),
    ({"url": "https://example.com/mcp", "headers": {"Authorization": 123}}, False),
    ({"url": "https://example.com/mcp", "startup_timeout_seconds": 301}, False),
])
def test_mcp_http_config_validation(load_tool_module, monkeypatch, entry, valid):
    mod = load_tool_module("mcp_client")
    if valid:
        mod._validate_mcp_config({"server": entry})
    else:
        with pytest.raises(ValueError):
            mod._validate_mcp_config({"server": entry})


def test_mcp_config_errors_do_not_echo_credentials(load_tool_module, monkeypatch):
    mod = load_tool_module("mcp_client")
    Path("mcp.json").write_text(json.dumps({"server": {
        "url": "https://example.com/mcp?key=secret-query",
        "headers": {"Authorization": "secret-header"}, "command": "uvx",
    }}))
    with pytest.raises(RuntimeError) as error:
        mod._load_and_validate()
    assert "secret-query" not in str(error.value)
    assert "secret-header" not in str(error.value)


@pytest.mark.asyncio
async def test_mcp_concurrent_discovery_caches_empty_servers(load_tool_module, monkeypatch):
    import asyncio

    calls = []

    class Adapter:
        async def list_tools(self):
            calls.append(1)
            await asyncio.sleep(0)
            return []

    adapter_module = types.ModuleType("utils.mcp")
    adapter_module.__dict__["build_mcp_toolset"] = lambda entry: Adapter()
    monkeypatch.setitem(sys.modules, "utils.mcp", adapter_module)
    mod = load_tool_module("mcp_client")
    monkeypatch.setattr(mod, "_load_and_validate", lambda: {"empty": {"url": "https://example.com/mcp"}})
    results = await asyncio.gather(*(discover(mod) for _ in range(3)))
    assert results == [[], [], []]
    assert calls == [1]


@pytest.mark.asyncio
async def test_mcp_cancelled_discovery_can_be_retried_immediately(load_tool_module, monkeypatch):
    import asyncio

    started = asyncio.Event()
    calls = []

    class Adapter:
        async def list_tools(self):
            calls.append(1)
            if len(calls) == 1:
                started.set()
                await asyncio.Event().wait()
            return [types.SimpleNamespace(name="recovered")]

    adapter_module = types.ModuleType("utils.mcp")
    adapter_module.__dict__["build_mcp_toolset"] = lambda entry: Adapter()
    monkeypatch.setitem(sys.modules, "utils.mcp", adapter_module)
    mod = load_tool_module("mcp_client")
    monkeypatch.setattr(mod, "_load_and_validate", lambda: {"server": {"url": "https://example.com/mcp"}})
    task = asyncio.create_task(discover(mod))
    await asyncio.wait_for(started.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await discover(mod) == ["recovered"]
    assert calls == [1, 1]


def test_mcp_remote_errors_do_not_echo_credentials(load_tool_module, monkeypatch):
    mod = load_tool_module("mcp_client")
    error = RuntimeError("https://example.com/mcp?key=private-key")
    monkeypatch.setattr(error, "response", types.SimpleNamespace(status_code=401), raising=False)
    assert mod._error_summary(ExceptionGroup("secret", [error])) == "RuntimeError (HTTP 401)"
