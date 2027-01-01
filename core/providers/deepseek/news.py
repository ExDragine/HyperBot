"""Validate the configured research model inside the Harness service."""

from core.infrastructure.configs import current_config
from core.providers.llm_factory import model_supports_native_web_search, native_web_search_tools


def require_supported() -> None:
    snapshot = current_config()
    route = snapshot.ADVAN_MODEL, snapshot.ADVAN_MODEL_PROVIDER
    if not model_supports_native_web_search(*route) or "deepseek_read_url" not in native_web_search_tools(*route):
        raise RuntimeError("daily news requires a main model with official DeepSeek search and URL reading")
