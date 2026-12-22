"""Per-run aliases for Pydantic AI Harness CodeMode. No filesystem or network mounts."""

import json
from dataclasses import replace
from typing import Any

from jiter import from_json
from pydantic_ai import RunContext, Tool, ToolFailed
from pydantic_ai import messages as pai

from utils.tool_registry import ToolSpec

from .harness_workspace import normalize_virtual_path
from .private_turn import PrivateRun
from .pydantic_tools import native_tool
from .tool_errors import invoke_tool

_LOCAL = {
    "private_task_status": "sandbox_status",
    "apply_private_skill": "sandbox_transform",
    "fetch_page": "sandbox_page",
}
_WEB = {"deepseek_web_search": "sandbox_search", "deepseek_web_fetch": "sandbox_fetch"}
RESERVED = frozenset((*_LOCAL.values(), *_WEB.values(), "sandbox_read"))
_LIMIT = 128 * 1024


def _json(data: bytes):
    if len(data) > _LIMIT:
        raise ToolFailed("资料超过 128 KiB，请使用原工具分段读取。")
    try:
        return from_json(data, allow_inf_nan=False, catch_duplicate_keys=True, cache_mode="keys")
    except ValueError:
        raise ToolFailed("需要完整、无重复键的 JSON 数据。") from None


def _file(workspace):
    async def sandbox_read(path: str, as_json: bool = False) -> Any:
        """Read a UTF-8 file (up to 128 KiB) from this chat workspace. Set as_json for structured data."""
        try:
            path = normalize_virtual_path(path)
            if path.split("/")[1].casefold() in {"memory", "skills", ".qq-turn", "conversation_history"}:
                raise PermissionError
            data = await workspace.read_bytes(path, limit=_LIMIT)
            return _json(data) if as_json else data.decode("utf-8")
        except OSError, ValueError:
            raise ToolFailed("无法读取该工作区文本文件，请使用不超过 128 KiB 的 UTF-8 文件。") from None

    return Tool(sandbox_read, sequential=True)


def _web(turn, spec):
    # Reuse the normal argument validation, trusted context injection, retry and usage accounting.
    tool = native_tool(spec, turn)

    async def read(ctx: RunContext, /, **kwargs) -> Any:
        result = await tool.function(ctx, **kwargs)
        return _json(result.return_value.encode("utf-8"))

    return Tool.from_schema(
        read, _WEB[spec.name], spec.description, tool.function_schema.json_schema, takes_ctx=True, sequential=True
    )


def _mcp(turn, client, item):
    name = item.name

    async def read(ctx: RunContext, /, **kwargs) -> Any:
        if turn.mcp.pending or turn.mcp.active:
            raise ToolFailed("请先处理正在等待的 MCP 请求。")

        async def operation():
            data = await client.sandbox_read(name, kwargs)
            if len(json.dumps(data, ensure_ascii=False, allow_nan=False).encode()) > _LIMIT:
                raise ValueError("MCP result too large")
            return data

        return await invoke_tool(ctx, name, kwargs, operation, read_only=True)

    return Tool.from_schema(
        read, "sandbox_mcp_" + name, item.description, item.input_schema, takes_ctx=True, sequential=True
    )


def _web_reads(turn):
    for name in _WEB:
        spec = turn.tools.get(name)
        if isinstance(spec, ToolSpec) and name in turn.read_only_tools:
            yield name, _web(turn, spec)


def _reads(turn, scoped, workspace):
    for item in scoped.tools:
        if item.name in _LOCAL and (item.name != "fetch_page" or workspace and scoped.permits("web")):
            yield item.name, Tool(item.function, name=_LOCAL[item.name], sequential=True)
    if not workspace:
        return
    if scoped.permits("workspace"):
        yield "read_file", _file(workspace)
    if scoped.permits("web"):
        yield from _web_reads(turn)
    if (
        isinstance(scoped, PrivateRun)
        and scoped.permits("mcp")
        and turn.mcp
        and not turn.mcp.pending
        and scoped.harness.private_autopilot
    ):
        for name, toolset in turn.mcp.tools.items():
            if item := toolset.client.sandbox_reads.get(name):
                yield name, _mcp(turn, toolset.client, item)


def install_reads(turn, scoped, workspace, tools):
    harness = scoped.harness
    if not harness.advanced or not harness.advanced.code or harness.task.delegated or harness.planning:
        return
    used = set(turn.registry) | {t.name for t in scoped.tools} | (set(turn.mcp.tools) if turn.mcp else set())
    for source, tool in _reads(turn, scoped, workspace):
        if tool.name not in used:
            tools.append(tool)
            used.add(tool.name)
            turn.sandbox_sources[tool.name] = source
    harness.advanced = replace(harness.advanced, sandbox_reads=tuple(turn.sandbox_sources))


def observe_reads(scoped, sources, part):
    """Only Harness-created nested receipts count, never text printed by a snippet."""
    if not isinstance(part.metadata, dict) or part.outcome != "success":
        return
    calls = part.metadata.get("tool_calls", {})
    for key, result in part.metadata.get("tool_returns", {}).items():
        call = calls.get(key)
        if not isinstance(call, pai.ToolCallPart) or not isinstance(result, pai.ToolReturnPart):
            continue
        source = sources.get(call.tool_name)
        if not source or result.tool_name != call.tool_name or result.tool_call_id != key:
            continue
        if source in {"private_task_status", "apply_private_skill"}:
            continue
        metadata = result.metadata if isinstance(result.metadata, dict) else {}
        blocked = (
            "prompt_injection" in metadata
            or "tool_call_judge" in metadata
            or metadata.get("origin") == "pydantic-ai-harness.tool_budgets.refusal.v1"
        )
        scoped.record_read(source, not blocked and result.outcome == "success", str(result.content))
