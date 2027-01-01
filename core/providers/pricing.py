"""Normalize provider counters before SDK accounting and price one model response in USD."""

from datetime import datetime
from decimal import Decimal
from urllib.parse import urlsplit

from chinese_calendar import holidays
from pydantic_ai.messages import ModelResponse
from pydantic_ai.usage import RequestUsage

from core.infrastructure.configs import ModelRates, current_config
from core.providers.deepseek.constants import API_HOST
from core.timeutil import SHANGHAI

# https://api-docs.deepseek.com/quick_start/pricing/ (2026-12). USD per million.
_FLASH = ModelRates(input=0.30, cache_read=0.006, output=1.20)
_PRO = ModelRates(input=1.32, cache_read=0.044, output=3.96)
_DEEPSEEK = {
    "deepseek-flash": _FLASH,
    "deepseek-v4-flash": _FLASH,
    "deepseek-v4-flash-vision-exp": _FLASH,
    "deepseek-v4.1-flash-1214": _FLASH,
    "deepseek-v4-pro": _PRO,
    "deepseek-v4-pro-0813": _PRO,
}


def normalize_cache(usage: RequestUsage) -> None:
    """DeepSeek Chat sometimes exposes only its flat counters in usage.details."""
    if usage.cache_read_tokens or usage.unmeasured_requests:
        return
    hit = usage.details.get("prompt_cache_hit_tokens")
    miss = usage.details.get("prompt_cache_miss_tokens")
    if type(hit) is not int or not 0 <= hit <= usage.input_tokens - usage.cache_write_tokens:
        return
    if miss is not None and (type(miss) is not int or hit + miss != usage.input_tokens):
        return
    usage.cache_read_tokens = hit


def _token_price(usage: RequestUsage, rates: ModelRates) -> Decimal:
    regular = usage.input_tokens - usage.cache_read_tokens - usage.cache_write_tokens
    short_write = usage.cache_write_tokens - usage.cache_write_1h_tokens
    write_rate = rates.input if rates.cache_write is None else rates.cache_write
    long_rate = write_rate if rates.cache_write_1h is None else rates.cache_write_1h
    components = (
        (regular, rates.input), (usage.cache_read_tokens, rates.cache_read),
        (short_write, write_rate), (usage.cache_write_1h_tokens, long_rate),
        (usage.output_tokens, rates.output),
    )
    if any(count < 0 for count, _ in components):
        raise ValueError("Inconsistent token counters")
    return sum((count * Decimal(str(rate)) for count, rate in components), Decimal(0)) / 1_000_000


def response_price(response: ModelResponse) -> Decimal | None:
    """Use the SDK-reported amount first. None delegates unknowns to SpendLimits."""
    usage = response.usage
    normalize_cache(usage)
    if usage.unmeasured_requests:
        return None
    if usage.cost is not None and usage.cost.is_finite() and usage.cost >= 0:
        return usage.cost
    host = urlsplit(response.provider_url or "").hostname
    model = response.model_name or ""
    if host and (rates := current_config().MODEL_RATES.get(f"{host}/{model}")):
        return _token_price(usage, rates)
    if (host == API_HOST or (not host and response.provider_name == "deepseek")) and (
        rates := _DEEPSEEK.get(model.lower())
    ):
        # OpenAI-compatible SDKs put the server creation time in provider_details.
        created = (response.provider_details or {}).get("timestamp")
        if not isinstance(created, datetime) or created.tzinfo is None:
            created = response.request_timestamp or response.timestamp
        local = created.astimezone(SHANGHAI)
        peak = local.weekday() < 5 and local.date() not in holidays and (9 <= local.hour < 12 or 14 <= local.hour < 18)
        cost = _token_price(usage, rates)
        return cost if peak else cost / 2
    try:
        return response.cost().total_price
    except (LookupError, ValueError):
        return None


def prepare_usage(response: ModelResponse) -> RequestUsage:
    """Fill the cost before the SDK stamps its own estimate, also for billed retries."""
    usage = response.usage
    if not usage.unmeasured_requests:
        try:
            usage.cost = response_price(response)
        except (ValueError, ArithmeticError):
            # Let the budget policy handle incomplete data; never silently price it at zero.
            usage.cost = None
    return usage
