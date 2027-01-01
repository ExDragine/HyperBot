import asyncio
import json
import logging
import os
import stat
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from mcp_types import Tool

logger = logging.getLogger(__name__)

_MCP_STARTUP_TIMEOUT_SECONDS = 30
_MCP_MAX_STARTUP_TIMEOUT_SECONDS = 300

_READ_GRANTS = {
    "type": "array",
    "items": {"type": "string", "pattern": "^[a-zA-Z_][a-zA-Z0-9_]{0,50}$"},
    "maxItems": 32,
    "uniqueItems": True,
}

_MCP_JSON_SCHEMA = {
    "type": "object",
    "additionalProperties": {
        "type": "object",
        "properties": {
            "headers": {"type": "object", "additionalProperties": {"type": "string"}},
            "url": {"type": "string", "minLength": 1},
            "transport": {"type": "string", "enum": ["streamable_http", "http"]},
            "sandbox_reads": _READ_GRANTS,
            "retry_reads": _READ_GRANTS,
            "startup_timeout_seconds": {
                "type": "number",
                "minimum": 5,
                "maximum": _MCP_MAX_STARTUP_TIMEOUT_SECONDS,
            },
        },
        "required": ["url"],
        "additionalProperties": False,
    },
}


def _validate_mcp_config(description: dict) -> None:
    """仅接受 HTTP(S) Streamable HTTP 端点，不支持启动本地进程。"""
    import jsonschema

    try:
        jsonschema.validate(description, _MCP_JSON_SCHEMA)
    except jsonschema.ValidationError as exc:
        location = ".".join(str(part) for part in exc.absolute_path) or "root"
        raise ValueError(f"MCP 配置字段无效: {location} ({exc.validator})") from None

    for name, entry in description.items():
        try:
            parsed = urlsplit(entry["url"])
            valid = parsed.scheme in {"http", "https"} and bool(parsed.hostname)
            _ = parsed.port
            valid = valid and not any(char.isspace() for char in entry["url"])
        except ValueError:
            valid = False
        if not valid:
            raise ValueError(f"MCP server '{name}': url 必须是有效的 HTTP(S) 地址") from None


def _check_mcp_json_file_permissions(path: str) -> None:
    """确保 mcp.json 文件权限安全（仅 owner 可写）。

    Windows 下 os.stat().st_mode 不反映 Unix 权限语义，跳过检查。
    """
    if os.name == "nt":
        return

    try:
        mode = os.stat(path).st_mode
        if mode & (stat.S_IWGRP | stat.S_IWOTH):
            logger.warning(
                "⚠️  mcp.json 文件权限不安全 (%s)，建议设为 0600 或 0644（仅 owner 可写）",
                oct(mode & 0o777),
            )
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"mcp.json 文件不存在: {path}") from exc
    except OSError as exc:
        raise OSError(f"无法读取 mcp.json: {exc}") from exc


def _load_and_validate(config_path: str = "mcp.json") -> dict:
    """加载并校验 mcp.json，安全异常时直接终止启动。"""
    _check_mcp_json_file_permissions(config_path)

    with open(config_path, encoding="utf-8") as f:
        description: dict = json.load(f)

    try:
        _validate_mcp_config(description)
    except ValueError as exc:
        raise RuntimeError(f"MCP 配置安全校验失败: {exc}") from exc

    return description


@dataclass
class _Server:
    name: str
    config: dict
    tools: list | None = None
    retry_at: float = 0


_RETRY_SECONDS = 60


def _error_summary(exc: BaseException) -> str:
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return f"{type(exc).__name__} (HTTP {status})" if status is not None else type(exc).__name__


async def _discover(name: str, server: _Server, *, factory) -> None:
    if server.tools is not None or time.monotonic() < server.retry_at:
        return
    try:
        async with asyncio.timeout(server.config.get("startup_timeout_seconds", _MCP_STARTUP_TIMEOUT_SECONDS)):
            server.tools = await factory(server.config).list_tools()
        logger.info("MCP 服务 '%s' 已加载 %d 个工具", name, len(server.tools))
    except Exception as exc:
        server.retry_at = time.monotonic() + _RETRY_SECONDS
        logger.warning("MCP 服务 '%s' 发现失败: %s；%ds 后可重试", name, _error_summary(exc), _RETRY_SECONDS)


_native_servers: dict[str, _Server] | None = None


async def _native_entries(reserved: set[str]) -> list:
    """Cache successful discovery only. Open fresh MCP sessions for each run."""
    from core.capabilities.mcp import build_mcp_toolset
    from core.concurrency import run_serialized

    async def load():
        global _native_servers
        # A stored remote handle may only be resumed against the current configuration.
        current = await asyncio.to_thread(_load_and_validate)
        if _native_servers is None:
            _native_servers = {name: _Server(name, entry) for name, entry in current.items()}
            logger.info("MCP 配置校验通过: %d 个服务", len(current))
        # Fail closed on removal or rotation. New credentials/endpoints still require restart.
        active = {name: server for name, server in _native_servers.items() if server.config == current.get(name)}
        await asyncio.gather(*(
            _discover(name, server, factory=build_mcp_toolset) for name, server in active.items()
        ))
        used = set(reserved)
        entries = []
        for server in active.values():
            tools = []
            for tool in server.tools or ():
                if tool.name not in used:
                    tools.append(tool)
                    used.add(tool.name)
            if tools:
                entries.append((server, tools))
        return entries

    return await run_serialized("native-mcp-discovery", load)


async def native_mcp_toolsets(reserved: set[str]) -> list:
    from core.capabilities.mcp import build_mcp_toolset

    return [
        build_mcp_toolset(server.config, tools=tools, server_name=server.name)
        for server, tools in await _native_entries(reserved)
    ]


@dataclass(frozen=True)
class DirectMcpTool:
    """Keep only a descriptor across independent news collection runs."""

    server_name: str
    entry: dict
    tool: Tool

    @property
    def name(self):
        return self.tool.name

    @property
    def args_schema(self):
        return self.tool.input_schema

    async def _check_server(self):
        current = await asyncio.to_thread(_load_and_validate)
        if current.get(self.server_name) != self.entry:
            raise PermissionError("MCP server changed")

    async def call(self, args: dict):
        from core.capabilities.mcp import build_mcp_toolset, require_unchanged_tool

        await self._check_server()
        async with build_mcp_toolset(self.entry) as toolset:
            require_unchanged_tool(self.tool, await toolset.list_tools())
            # Discovery can outlive the operator's authorization for this server.
            await self._check_server()
            return await toolset.direct_call_tool(self.name, args)


async def native_mcp_function(*names: str) -> DirectMcpTool | None:
    entries = await _native_entries(set())
    for name in names:
        for server, tools in entries:
            for item in tools:
                if item.name == name:
                    return DirectMcpTool(server.name, server.config, item)
    return None
