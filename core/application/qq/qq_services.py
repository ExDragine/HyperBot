"""Trusted QQ services supplied by the host, outside model-visible tool arguments."""

from __future__ import annotations

from typing import TYPE_CHECKING

from core.contracts.qq import QqServices

if TYPE_CHECKING:
    from core.contracts.agent_context import AgentContext


_host: QqServices | None = None


def bind_qq_services(host: QqServices) -> None:
    """Install the host for QQ callers that do not own an AgentContext."""
    global _host
    _host = host


def default_qq_services() -> QqServices:
    if _host is None:
        raise ValueError("No QQ host has been configured")
    return _host


def services_for(context: AgentContext) -> QqServices:
    if context.qq_services is not None:
        return context.qq_services
    return default_qq_services()
