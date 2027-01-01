"""Google Gemini adapter. No vendor extensions are sent to Google routes."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from core.providers.base import GENERATE_CONTENT, BaseChatAdapter, Route


class GoogleAdapter(BaseChatAdapter):
    type = "google"
    api_modes = frozenset({GENERATE_CONTENT})
    default_api_mode = GENERATE_CONTENT
    default_profiles = {"google": {"type": "google", "api_mode": GENERATE_CONTENT}}
    model_prefixes = ("gemini-", "google")

    def structured_output_method(self, route: Route, capabilities: Mapping[str, Any]) -> str:
        return "json_schema"
