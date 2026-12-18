"""Google Gemini adapter. No vendor extensions are sent to Google routes."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..base import GENERATE_CONTENT, BaseChatAdapter, Route


class GoogleAdapter(BaseChatAdapter):
    type = "google"
    api_modes = frozenset({GENERATE_CONTENT})
    default_api_mode = GENERATE_CONTENT
    default_profiles = {"google": {"type": "google", "api_mode": GENERATE_CONTENT}}
    model_prefixes = ("gemini-", "google")
    valid_kwargs = frozenset({"streaming", "max_retries", "timeout", "temperature", "profile"})
    api_key_field = "google_api_key"
    base_url_field = "base_url"

    def model_class(self) -> Any:
        from langchain_google_genai import ChatGoogleGenerativeAI

        return ChatGoogleGenerativeAI

    def structured_output_method(self, route: Route, capabilities: Mapping[str, Any]) -> str:
        return "json_schema"
