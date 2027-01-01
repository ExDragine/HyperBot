"""Anthropic adapter and first-party Anthropic request semantics."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from core.providers.base import MESSAGES, BaseChatAdapter, BaseVendor, Route, targets_https_api


class AnthropicAdapter(BaseChatAdapter):
    type = "anthropic"
    api_modes = frozenset({MESSAGES})
    default_api_mode = MESSAGES
    tool_search_model_markers = ("claude",)
    default_profiles = {"anthropic": {"type": "anthropic", "api_mode": MESSAGES}}
    model_prefixes = ("claude-", "anthropic")

    def structured_output_method(self, route: Route, capabilities: Mapping[str, Any]) -> str:
        return "function_calling"


class AnthropicVendor(BaseVendor):
    name = "anthropic"

    def serves(self, route: Route) -> bool:
        return (
            route.adapter == "anthropic"
            and route.api_mode == MESSAGES
            and targets_https_api(route, "api.anthropic.com", allow_default=True)
        )

    def request_overrides(self, route: Route, *, user_id: str, cache_key: str) -> dict[str, Any]:
        return {"model_kwargs": {"cache_control": {"type": "ephemeral"}}}

    def structured_output_method(self, route: Route, capabilities: Mapping[str, Any]) -> str | None:
        return "json_schema" if capabilities.get("structured_output") is True else None
