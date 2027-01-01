"""Decode only completed, attributable provider web calls as research evidence."""

import hashlib
from datetime import UTC, datetime
from urllib.parse import urlsplit

from core.application.news.schemas import Article, Edition, canonical_url, compact
from core.application.news.sources import publication_time
from core.contracts.transcript import TurnMessage
from core.providers.deepseek.evidence import deepseek_web_calls


class DeepSeekEvidence:
    def articles(self, messages: tuple[TurnMessage, ...], edition: Edition) -> list[Article]:
        return _articles_from_messages(messages, edition)


def _web_call_records(messages):
    for message in messages:
        if getattr(message, "role", None) != "assistant":
            continue
        for block in deepseek_web_calls(message):
            action = block.get("action")
            if block.get("status") != "completed" or not isinstance(action, dict):
                continue
            if block.get("kind") in {"search", "deep_search"} and action.get("type") == "search":
                sources = action.get("sources")
                if isinstance(sources, list):
                    yield from ((item, True) for item in sources if isinstance(item, dict))
            elif isinstance(page := block.get("page"), dict):
                yield page, False


def _article_records(messages) -> dict[str, dict]:
    records: dict[str, dict] = {}
    for item, is_search in _web_call_records(messages):
        try:
            url = canonical_url(str(item.get("url") or ""))
        except ValueError:
            continue
        record = records.setdefault(url, {"url": url})
        if is_search:
            record.update({key: item[key] for key in ("title", "snippet", "published_at", "site_name") if item.get(key)})
        elif item.get("published_at"):
            record.setdefault("published_at", item["published_at"])
    return records


def _articles_from_messages(messages, edition: Edition) -> list[Article]:
    now = datetime.now(UTC)
    timezone = edition.scheduled_at.tzinfo
    articles = []
    for record in _article_records(messages).values():
        title = compact(str(record.get("title") or ""))[:300]
        text = compact(str(record.get("snippet") or ""))[:6000]
        if len(title) < 1 or len(text) < 40:
            continue
        url = record["url"]
        fingerprint = hashlib.sha256((title + "\n" + text).encode()).hexdigest()
        articles.append(
            Article(
                article_id=hashlib.sha256((url + fingerprint).encode()).hexdigest()[:32],
                url=url,
                title=title,
                text=text,
                source=str(record.get("site_name") or urlsplit(url).hostname or "deepseek"),
                provider="deepseek",
                published_at=publication_time(record.get("published_at"), default_timezone=timezone),
                fetched_at=now,
                fingerprint=fingerprint,
            )
        )
    return articles
