from __future__ import annotations

from contextlib import asynccontextmanager
from urllib.parse import urlsplit

from pydantic_ai import PromptedOutput

from ..core import invoke
from .pydantic_ai import PydanticAIModel


class OpenAIModel(PydanticAIModel):
    """Lazy OpenAI Chat Completions adapter. Provide fresh credentials per call."""

    def __init__(self, *, model, base_url, api_key, timeout=30, client_factory=None):
        parsed = urlsplit(base_url)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("HTTPS endpoint required")
        self.model, self.url, self.key, self.timeout, self.factory = (
            model,
            base_url,
            api_key,
            timeout,
            client_factory,
        )

    def output(self, schema):
        return PromptedOutput(schema) if schema else str

    @asynccontextmanager
    async def open(self):
        from pydantic_ai.models.openai import OpenAIChatModel
        from pydantic_ai.providers.openai import OpenAIProvider

        factory = self.factory
        if not factory:
            from openai import AsyncOpenAI

            factory = AsyncOpenAI
        key = await invoke(self.key)
        if not key:
            raise ValueError("credential unavailable")
        async with factory(api_key=key, base_url=self.url, timeout=self.timeout, max_retries=0) as client:
            yield OpenAIChatModel(self.name, provider=OpenAIProvider(openai_client=client))
