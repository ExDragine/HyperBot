"""Trusted side of ACP callbacks. No arbitrary bot methods or caller-supplied identities."""

import asyncio
import inspect
from base64 import b64encode
from contextlib import suppress
from dataclasses import replace
from functools import cache
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory

from core.application.qq.group_turn import GroupRun
from core.application.qq.private_turn import SCHEDULED_SCOPES, PrivateChatRun
from core.application.qq.qq_turn import bind_turn, current_turn, service_tool_allowed
from core.application.qq.tool_policy import (
    BROAD_QQ_CAPABILITIES,
    QQ_MODULE_CAPABILITIES,
    QQ_POLICY_MODULES,
    validate_qq_tool,
)
from core.capabilities.declarations import PlatformQuery, QueryContext, ToolResult, ToolSpec
from core.concurrency import conversation_workspace_key
from core.contracts.agent_context import AgentContext
from core.contracts.ens_gate import _ens_prefix
from core.contracts.qq import QqServices
from core.contracts.recovery import GroupSources
from core.contracts.runtime import AgentRuntimeRequest
from core.contracts.tools import HOST_TOOLS, PLATFORM_QUERIES, REVIEWED_TOOLS, ToolFailure
from core.infrastructure.milky_errors import is_milky_transport_error
from core.infrastructure.paths import state_dir

from .files import FILE_FIELDS, attachment_path, bind_upload, read_bytes
from .wire import Grant


@cache
def _host_tools():
    """Load only reviewed QQ modules. The host never loads skills or native toolsets."""
    entries = {}
    for module in sorted(QQ_POLICY_MODULES):
        for item in vars(import_module(f"tools.{module}")).values():
            if not isinstance(item, (PlatformQuery, ToolSpec)) or item.name not in HOST_TOOLS:
                continue
            validate_qq_tool(module, item.name)
            if item.name in entries:
                raise ValueError("Duplicate platform tool")
            read = item.name in PLATFORM_QUERIES.get(module, ())
            entries[item.name] = item, QQ_MODULE_CAPABILITIES.get(module, frozenset()), read
    from core.providers.deepseek.tools.balance import get_deepseek_api_balance

    entries[get_deepseek_api_balance.name] = get_deepseek_api_balance, frozenset(), True
    return entries


class Turn:
    """A unique session binds a single authorized request to the live host."""

    def __init__(self, request: AgentRuntimeRequest, services: QqServices | None, reporter=None):
        self.request = request
        self.services = services
        self.reporter = reporter
        self.content: list = []
        self.calls: set[str] = set()
        self.running: set[asyncio.Task] = set()
        self.scope = None
        self.group = None
        self.grant = self._authorize()

    def _authorize(self) -> Grant:
        request = self.request
        if request.job_prompt == "daily-news":
            if request.allow_local_tools or request.conversation or request.user_id:
                raise PermissionError("Invalid news binding")
            return Grant(profile="news")
        chat = request.conversation
        if chat and chat.platform != "qq" and request.job_prompt is None and not request.workspace_key:
            return Grant(profile="chat", progress=self.reporter is not None)
        if chat is None or chat.platform != "qq" or not chat.account_id or not request.user_id:
            raise PermissionError("Missing QQ binding")
        group = int(chat.conversation_id) if chat.kind == "group" else None
        scope = current_turn(request.user_id, group)
        if scope is None or (isinstance(scope, GroupRun) and scope.bot_id != chat.account_id):
            raise PermissionError("Missing authenticated scope")
        if request.workspace_key != conversation_workspace_key(request.user_id, group):
            raise PermissionError("Workspace mismatch")
        self.group = group
        if request.job_prompt == "scheduled-task":
            if scope.scopes != SCHEDULED_SCOPES:
                raise PermissionError("Expected restricted scope")
            return Grant(profile="scheduled")
        return self._foreground(scope, group, chat)

    def _foreground(self, scope, group, chat) -> Grant:
        request = self.request
        if not isinstance(scope, (PrivateChatRun, GroupRun)) or self.services is None:
            raise PermissionError("Invalid foreground binding")
        if not request.principal or request.principal.id != scope.user_id or not scope.permits("platform"):
            raise PermissionError("Invalid QQ principal")
        if isinstance(scope, GroupRun):
            if scope.addressed == request.allow_silent_reply or group != scope.group_id:
                raise PermissionError("Invalid group scope")
        elif chat.kind != "private" or chat.conversation_id != scope.user_id:
            raise PermissionError("Invalid private peer")
        self.scope = scope
        wake = None
        if group is not None:
            with suppress(Exception):  # Same fallback as the system prompt.
                wake = self.services.group_wake_word(group)
        prefix = _ens_prefix.get()
        return Grant(
            profile="private" if group is None else "group", input_text=scope.input_text,
            owner=group is None and self.services.is_bot_owner(scope.user_id), wake=wake,
            attachments=tuple(sorted(scope.attachment_paths)),
            prefix=prefix if prefix in ("ve", "vep") else "", progress=self.reporter is not None,
            sources=scope.checkpoint.sources if isinstance(scope, GroupRun) and scope.checkpoint else None,
        )

    def revoke(self):
        for task in tuple(self.running):
            task.cancel()

    async def handle(self, method: str, params: dict) -> dict:
        task = asyncio.current_task()
        if task is None or self.scope is None or self.services is None:
            raise PermissionError("No QQ service grant")
        self.running.add(task)
        try:
            if method == "qq/inherit" and isinstance(self.scope, GroupRun) and self.scope.checkpoint:
                prior = GroupSources.model_validate(params["prior"])
                return {"allowed": await self.scope.checkpoint.inherit(prior)}
            if method == "qq/recalled" and isinstance(self.scope, GroupRun):
                paths = await self.services.recalled_attachment_paths(int(self.scope.bot_id), self.scope.group_id)
                return {"paths": paths}
            if method == "qq/attachment":
                return await self._attachment(params["path"])
            if method == "qq/tool":
                return await self._invoke(params)
            raise PermissionError("Unsupported host operation")
        finally:
            self.running.discard(task)

    async def _attachment(self, virtual):
        if self.scope is None or self.services is None or virtual not in self.scope.attachment_paths:
            raise PermissionError("Unbound attachment")
        if isinstance(self.scope, GroupRun):
            recalled = await self.services.recalled_attachment_paths(int(self.scope.bot_id), self.scope.group_id)
            if virtual in recalled:
                return {}
        root = state_dir().absolute() / "sandbox" / "memory"
        path = attachment_path(root, str(self.request.workspace_key), virtual)
        try:
            raw = await asyncio.to_thread(read_bytes, path)
        except (OSError, ValueError):
            return {}
        return {"data": b64encode(raw).decode("ascii")}

    def _authorized_tool(self, params: dict):
        name, args, call = params["name"], params["args"], params["call"]
        if name not in HOST_TOOLS or not call or call in self.calls or not isinstance(args, dict):
            raise PermissionError("Invalid or repeated tool invocation")
        if {"context", "workspace", "state", "tool_call_id"} & args.keys():
            raise PermissionError("Injected arguments are reserved")
        self.calls.add(call)
        scope, req, services = self.scope, self.request, self.services
        if not scope or not services or not req.conversation or not req.principal or not scope.permits("platform"):
            raise PermissionError("Inactive turn")
        if not req.allow_local_tools:
            raise PermissionError("Local tools disabled")
        record = _host_tools().get(name)
        if record is None:
            raise PermissionError("Unregistered QQ tool")
        impl, required, read_only = record
        if not (BROAD_QQ_CAPABILITIES | required).intersection(req.capabilities):
            raise PermissionError("Missing QQ capability")
        if isinstance(scope, GroupRun):
            reads = {name} if read_only else set()
            if name in REVIEWED_TOOLS or not scope.allow_tool(name, reads, False) or not scope.permits_call(args):
                raise PermissionError("Invalid group tool or target")
        return impl, scope, req, services, read_only

    async def _invoke(self, params: dict) -> dict:
        name, args, call = params["name"], params["args"], params["call"]
        impl, scope, req, services, read_only = self._authorized_tool(params)
        ctx = await self._context(scope, req, services)
        if not service_tool_allowed(name, ctx, scope):
            raise PermissionError("Service unavailable")
        with bind_turn(scope):
            try:
                if any(args.get(field) for field in FILE_FIELDS):
                    with TemporaryDirectory() as root:
                        values = await asyncio.to_thread(bind_upload, args, params.get("upload"), Path(root))
                        return await _run_tool(impl, replace(ctx, workspace_dir=root, virtual_roots={}), values)
                result = await _run_tool(impl, ctx, args)
                if name == "get_message":
                    result["attachments"] = sorted(scope.attachment_paths)
                return result
            except Exception as exc:
                # Retry only definitive transient reads. A write keeps its call ID consumed.
                if is_milky_transport_error(exc) or isinstance(exc, (ConnectionError, TimeoutError)):
                    if read_only:
                        self.calls.discard(call)
                    return {"error": "transport"}
                return {"error": _error_kind(exc)}

    async def _context(self, scope, req, services):
        root = state_dir().absolute() / "sandbox"
        key = conversation_workspace_key(scope.user_id, self.group)
        blocked = ()
        if isinstance(scope, GroupRun):
            recalled = await services.recalled_attachment_paths(int(scope.bot_id), scope.group_id)
            blocked = ("/conversation_history/", "/.qq-turn/", *recalled)
        return AgentContext(
            user_id=scope.user_id, group_id=self.group, group_member_role=req.principal.role,
            conversation=req.conversation, principal=req.principal, capabilities=req.capabilities,
            virtual_roots={f"/memory/{key}/": str(root / "memory" / key)},
            blocked_virtual_paths=blocked, qq_services=services,
        )


def _error_kind(exc):
    if isinstance(exc, PermissionError):
        return "denied"
    if isinstance(exc, ValueError):
        return "invalid"
    return "unknown"


async def _run_tool(impl, ctx, args):
    if isinstance(impl, PlatformQuery):
        value = await impl.function(QueryContext(ctx), **args)
    else:
        fn = impl.function
        if "context" in inspect.signature(fn).parameters:
            args = {**args, "context": ctx}
        value = await fn(**args)
    artifact = None
    if isinstance(value, ToolResult):
        value, artifact = value
    if isinstance(value, ToolFailure):
        if value.cause:
            raise value.cause
        return {"failure": str(value)}
    return {"content": value, "artifact": artifact}
