# ruff: noqa: S101
from datetime import UTC, datetime
from decimal import Decimal

import httpx2
import pytest
from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse
from pydantic_ai.models.deepseek import DeepSeekChatModel
from pydantic_ai.providers.deepseek import DeepSeekProvider
from pydantic_ai.usage import RequestUsage

from core.infrastructure import spend
from core.infrastructure.configs import ModelRates, parse_config
from core.infrastructure.weekly_budget import WeeklyBudget
from core.providers.pricing import normalize_cache, prepare_usage, response_price
from core.runtime.usage import MeteredModel, ModelAttempts, collect_run_usage
from test.configuration import overrides

PEAK = datetime(2026, 12, 25, 1, tzinfo=UTC)


def test_weekly_migration():
    def limit(**kw):
        return parse_config({"config_version": 2, "limits": kw}).limits.qq_weekly_usd_limit

    assert limit() == limit(qq_weekly_token_limit=8000) == 1
    assert limit(qq_weekly_token_limit=0) == 0
    assert limit(qq_weekly_token_limit=0, qq_weekly_usd_limit=1.25) == 1.25
    for invalid in (-1, float("inf"), float("nan")):
        with pytest.raises(ValueError):
            limit(qq_weekly_usd_limit=invalid)


@pytest.mark.asyncio
@pytest.mark.parametrize("compatible", [True, False])
async def test_native_deepseek_usage_through_sdk(compatible, monkeypatch, tmp_path):
    engine = spend.get_engine(f"sqlite:///{tmp_path / 'quota.db'}")
    monkeypatch.setattr(spend, "get_engine", lambda: engine)
    quota = WeeklyBudget("42", 1)
    raw = {
        "prompt_tokens": 100000, "completion_tokens": 1000, "total_tokens": 101000,
        "prompt_cache_hit_tokens": 90000, "prompt_cache_miss_tokens": 10000,
        "completion_tokens_details": {"reasoning_tokens": 600},
    }
    if compatible:
        raw["prompt_tokens_details"] = {"cached_tokens": 90000}

    def respond(request):
        return httpx2.Response(200, json={
            "id": "sample", "model": "deepseek-flash", "object": "chat.completion",
            "created": int(PEAK.timestamp()), "usage": raw,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
        })

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as client:
        provider = DeepSeekProvider(api_key="offline", http_client=client)
        model = MeteredModel(DeepSeekChatModel("deepseek-flash", provider=provider), "main", ModelAttempts(limit=1))
        with collect_run_usage() as stats:
            run = await Agent(model, capabilities=[quota.limits]).run("test")
            result = run.all_messages()[-1]
    assert await quota.remaining() == Decimal("0.99526")
    engine.dispose()
    assert result.usage.cache_read_tokens == 90000
    assert result.usage.total_tokens == 101000
    assert result.usage.cost == Decimal("0.00474")
    usage = stats.snapshot()
    assert usage["uncached_input_tokens"] == 10000
    assert usage["estimated_usd_nano"] == 4740000
    assert usage["calls"][0]["reasoning_tokens"] == 600
    assert usage["models"][0]["output_tokens"] == 1000


@pytest.mark.parametrize(("day", "hour", "peak"), [
    (25, 0, False), (25, 1, True), (25, 4, False), (25, 6, True), (25, 10, False), (26, 2, False),
])
def test_peak_pricing(day, hour, peak):
    response = ModelResponse(parts=[], model_name="deepseek-v4-pro", provider_name="deepseek",
                             timestamp=PEAK.replace(day=day, hour=hour), usage=RequestUsage(input_tokens=1000000))
    assert response_price(response) == Decimal("1.32" if peak else "0.66")
    response.timestamp = datetime(2026, 10, 1, 2, tzinfo=UTC)
    assert response_price(response) == Decimal("0.66")


def test_cache_writes_and_reported_cost_take_precedence(monkeypatch):
    monkeypatch.setattr(overrides(), "MODEL_RATES", {
        "example.com/model": ModelRates(input=1, output=2, cache_read=0.1, cache_write=3, cache_write_1h=5),
    })
    u = RequestUsage(input_tokens=100, output_tokens=20, cache_read_tokens=60, cache_write_tokens=15,
                     cache_write_1h_tokens=5, output_reasoning_tokens=10)
    r = ModelResponse(parts=[], model_name="model", provider_url="https://example.com/v1", usage=u)
    assert prepare_usage(r).cost == Decimal("0.000126")
    u.cost = Decimal("0.000001")
    assert response_price(r) == u.cost
    u.cost = Decimal(0)
    assert response_price(r) == 0
    assert response_price(ModelResponse(parts=[], model_name="unknown", usage=RequestUsage(input_tokens=1))) is None


@pytest.mark.parametrize(("hit","miss"), [(99, 2), (-1, 101), (101, -1), (True, 99)])
def test_invalid_cache_fields_never_discount_input(hit, miss):
    u = RequestUsage(input_tokens=100, details={"prompt_cache_hit_tokens": hit, "prompt_cache_miss_tokens": miss})
    normalize_cache(u)
    assert u.cache_read_tokens == 0


@pytest.mark.asyncio
async def test_unpriced_request_is_recorded_and_stops_the_turn(tmp_path, monkeypatch):
    from pydantic_ai.models.function import FunctionModel
    from pydantic_ai_harness.spend_limits import UnpricedModelError

    from core.runtime.execution import failure_code

    engine = spend.get_engine(f"sqlite:///{tmp_path / 'unknown.db'}")
    monkeypatch.setattr(spend, "get_engine", lambda: engine)
    quota = WeeklyBudget("42", 1)

    async def unknown(messages, info):
        return ModelResponse(parts=[], usage=RequestUsage(input_tokens=11))

    with pytest.raises(UnpricedModelError) as exc:
        await Agent(FunctionModel(unknown, model_name="unknown-custom"), capabilities=[quota.limits]).run("test")
    assert failure_code(exc.value) == "model_unpriced"
    (status,) = await quota.limits.status(scope=quota._scope())
    assert status.spent.unpriced_requests == 1
    assert status.spent.tokens == 11
    engine.dispose()
