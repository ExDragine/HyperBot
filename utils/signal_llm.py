from typing import Any

from pydantic import BaseModel

from utils.configs import EnvConfig
from utils.llm_factory import (
    provider_decision_extra_body,
    provider_signal_extra_body,
)


class DecisionLLM:
    """Low-overhead LLM wrapper for provider-aware structured decisions."""

    _model_attribute = "DECISION_MODEL"
    _provider_attribute = "DECISION_MODEL_PROVIDER"
    _request_tag = "frontier:decision"
    _extra_body_resolver = staticmethod(provider_decision_extra_body)

    def __init__(
        self,
        *,
        model: str | None = None,
        provider: str | None = None,
        max_retries: int = 2,
        timeout: int = 30,
    ):
        self.model = model or getattr(EnvConfig, self._model_attribute)
        self.provider = getattr(EnvConfig, self._provider_attribute) if provider is None else provider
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
            "tags": [self._request_tag],
        }
        if temperature is not None:
            kwargs["temperature"] = temperature
        if model_kwargs is not None:
            kwargs["model_kwargs"] = model_kwargs
        payload = self._extra_body_resolver(self.model, self.provider)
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
        from utils.agents.pydantic_auxiliary import run_auxiliary
        return await run_auxiliary(
            kwargs, system_prompt.strip() or "按指定结构返回判断结果。", user_prompt,
            schema=schema, method=method, allow_prose=True, component=self._request_tag.removeprefix("frontier:"),
        )


class SignalLLM(DecisionLLM):
    """Deprecated compatibility wrapper for the former Signal name."""

    _model_attribute = "SIGNAL_MODEL"
    _provider_attribute = "SIGNAL_MODEL_PROVIDER"
    _request_tag = "frontier:signal"
    _extra_body_resolver = staticmethod(provider_signal_extra_body)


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


async def signal_structured(
    system_prompt: str,
    user_prompt: str,
    schema: type[BaseModel],
    *,
    temperature: float | None = None,
    model_kwargs: dict | None = None,
    extra_body: dict | None = None,
    method: str | None = None,
) -> Any:
    """Deprecated compatibility entry point.

    A normal runtime reload keeps the legacy aliases equal to the decision
    settings, so old imports still emit decision-tagged requests.  Tests and
    external integrations that intentionally override only the old settings
    continue to exercise the legacy wrapper.
    """

    model_matches_decision = getattr(EnvConfig, "SIGNAL_MODEL", None) == getattr(EnvConfig, "DECISION_MODEL", None)
    provider_matches_decision = getattr(EnvConfig, "SIGNAL_MODEL_PROVIDER", None) == getattr(
        EnvConfig, "DECISION_MODEL_PROVIDER", None
    )
    client = DecisionLLM if model_matches_decision and provider_matches_decision else SignalLLM
    return await client().structured(
        system_prompt,
        user_prompt,
        schema,
        method=method,
        temperature=temperature,
        model_kwargs=model_kwargs,
        extra_body=extra_body,
    )
