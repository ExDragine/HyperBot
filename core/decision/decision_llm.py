from typing import Any

from pydantic import BaseModel

from core.infrastructure.configs import RuntimeConfig, current_config
from core.providers.llm_factory import (
    provider_decision_extra_body,
)


class DecisionLLM:
    """Low-overhead LLM wrapper for provider-aware structured decisions."""

    def __init__(
        self,
        *,
        config: RuntimeConfig | None = None,
        model: str | None = None,
        provider: str | None = None,
        max_retries: int = 2,
        timeout: int = 30,
    ):
        snapshot = config or current_config()
        self.model = model or snapshot.DECISION_MODEL
        self.provider = snapshot.DECISION_MODEL_PROVIDER if provider is None else provider
        self.max_retries = max_retries
        self.timeout = timeout

    def _llm_kwargs(
        self,
        *,
        temperature: float | None = None,
        model_kwargs: dict | None = None,
        extra_body: dict | None = None,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "model": self.model,
            "streaming": False,
            "max_retries": self.max_retries,
            "timeout": self.timeout,
            "provider": self.provider,
            "tags": ["hyperbot:decision"],
        }
        if temperature is not None:
            kwargs["temperature"] = temperature
        if model_kwargs is not None:
            kwargs["model_kwargs"] = model_kwargs
        payload = provider_decision_extra_body(self.model, self.provider)
        if extra_body:
            payload.update(extra_body)
        if payload:
            kwargs["extra_body"] = payload
        return kwargs

    async def structured(
        self,
        system_prompt: str,
        user_prompt: str,
        schema: type[BaseModel],
        *,
        method: str | None = None,
        temperature: float | None = None,
        model_kwargs: dict | None = None,
        extra_body: dict | None = None,
    ) -> Any:
        kwargs = self._llm_kwargs(temperature=temperature, model_kwargs=model_kwargs, extra_body=extra_body)
        from core.runtime.pydantic_auxiliary import run_auxiliary
        return await run_auxiliary(
            kwargs, system_prompt.strip() or "按指定结构返回判断结果。", user_prompt,
            schema=schema, method=method, allow_prose=True, component="decision",
        )


async def decision_structured(
    system_prompt: str,
    user_prompt: str,
    schema: type[BaseModel],
    *,
    temperature: float | None = None,
    model_kwargs: dict | None = None,
    extra_body: dict | None = None,
    method: str | None = None,
) -> Any:
    """Run one structured decision using the configured decision model."""

    return await DecisionLLM().structured(
        system_prompt,
        user_prompt,
        schema,
        method=method,
        temperature=temperature,
        model_kwargs=model_kwargs,
        extra_body=extra_body,
    )
