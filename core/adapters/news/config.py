"""Read the host's news configuration and validate it with the application model."""

import tomllib
from pathlib import Path

from core.application.news.config import NewsConfig
from core.infrastructure.paths import deployment_option


def load_news_config(path: Path | None = None) -> NewsConfig:
    path = path or Path(deployment_option("HYPERBOT_NEWS_CONFIG") or "news.toml")
    if not path.exists():
        return NewsConfig()
    with path.open("rb") as file:
        data = tomllib.load(file)
    if set(data) != {"news"} or not isinstance(data["news"], dict):
        raise ValueError("news.toml must contain exactly one [news] section")
    options = data["news"].copy()
    options.pop("sources", None)
    return NewsConfig.model_validate(options)
