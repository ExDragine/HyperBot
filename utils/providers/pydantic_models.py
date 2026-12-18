"""Construct native Pydantic AI models from resolved HyperBot routes."""

import os
from typing import Any, cast

from pydantic_ai.models import Model
from pydantic_ai.settings import ModelSettings

from .base import GENERATE_CONTENT, MESSAGES, RESPONSES, Route, clean
from .deepseek.constants import DEFAULT_BASE_URL


def _settings(route: Route, options: dict) -> dict[str, Any]:
    settings = {k: options[k] for k in ("timeout", "max_retries", "temperature", "max_tokens") if k in options}
    if route.model.lower().startswith("gpt-6.2-"):
        settings.pop("temperature", None)
    extensions = dict(options.get("model_kwargs") or {})
    if route.api_mode not in (GENERATE_CONTENT, MESSAGES):
        for key in ("prompt_cache_key", "user"):
            if key in extensions:
                settings[f"openai_{key}"] = extensions.pop(key)
        if effort := options.get("reasoning_effort"):
            settings["openai_reasoning_effort"] = effort
        settings["openai_include_raw_annotations"] = True
    if route.api_mode == RESPONSES:
        settings["openai_store"] = route.profile.get("responses_store", False)
        if verbosity := options.get("verbosity"):
            settings["openai_text_verbosity"] = verbosity
    if route.api_mode not in (GENERATE_CONTENT, MESSAGES):
        extensions.update(options.get("extra_body", {}))
    if extensions:
        settings["extra_body"] = extensions
    return settings


def build_model(route: Route, *, deepseek: bool, web: bool, options: dict) -> Model:
    settings = cast(ModelSettings, _settings(route, options))
    # Never let a keyless gateway inherit a different account's SDK credentials.
    key = clean(route.profile.get("api_key")) or "api-key-not-set"
    url = route.base_url or None
    if route.api_mode == GENERATE_CONTENT:
        from pydantic_ai.models.google import GoogleModel
        from pydantic_ai.providers.google import GoogleProvider

        return GoogleModel(route.model, provider=GoogleProvider(api_key=key, base_url=url), settings=settings)
    if route.api_mode == MESSAGES:
        from pydantic_ai.models.anthropic import AnthropicModel
        from pydantic_ai.providers.anthropic import AnthropicProvider

        provider = AnthropicProvider(api_key=key, base_url=url)
        if deepseek and web:
            from .deepseek.pydantic_messages import DeepSeekMessagesModel

            # Retain the former Messages default and request JSON. Automatic
            # SSE conversion can drop DeepSeek-only fields from block deltas.
            return DeepSeekMessagesModel(route.model, provider=provider, settings={**settings, "max_tokens": 4096})
        return AnthropicModel(route.model, provider=provider, settings=settings)
    if deepseek or route.adapter == "deepseek":
        from pydantic_ai.models.deepseek import DeepSeekChatModel, DeepSeekResponsesModel
        from pydantic_ai.providers.deepseek import DeepSeekModelProfile, DeepSeekProvider

        base = url or os.getenv("DEEPSEEK_API_BASE") or DEFAULT_BASE_URL
        provider = DeepSeekProvider(api_key=key, base_url=base)
        model = DeepSeekResponsesModel if route.api_mode == RESPONSES else DeepSeekChatModel
        profile = DeepSeekModelProfile(**(provider.model_profile(route.model) or {}))
        profile["deepseek_supports_web_tools"] = deepseek and web
        if web and route.api_mode == RESPONSES:
            settings = cast(ModelSettings, {**settings, "openai_store": False})
        return model(route.model, provider=provider, profile=profile, settings=settings)

    from pydantic_ai.models.openai import OpenAIChatModel, OpenAIResponsesModel
    from pydantic_ai.providers.openai import OpenAIProvider

    cls = OpenAIResponsesModel if route.api_mode == RESPONSES else OpenAIChatModel
    return cls(route.model, provider=OpenAIProvider(api_key=key, base_url=url), settings=settings)
