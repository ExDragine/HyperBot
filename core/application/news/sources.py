"""Source-independent collection, eligibility and retry policy."""

import asyncio
import datetime as dt
from collections import Counter
from collections.abc import Sequence
from email.utils import parsedate_to_datetime

from .config import NewsConfig
from .ports import NewsSource
from .schemas import eligible


class SourceError(RuntimeError):
    def __init__(self, code, retryable=False):
        super().__init__(code)
        self.retryable = retryable


def publication_time(value, default_timezone=None):
    if not isinstance(value, str):
        return None
    try:
        parsed = dt.datetime.fromisoformat(value)
    except ValueError:
        try:
            parsed = parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            parsed = None
    if parsed is None and default_timezone is not None:
        try:
            parsed = dt.datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=default_timezone)
        except (TypeError, ValueError):
            return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        if default_timezone is None:
            return None
        parsed = parsed.replace(tzinfo=default_timezone)
    return parsed.astimezone(dt.UTC)


class SourcePool:
    def __init__(self, sources: Sequence[NewsSource], cfg: NewsConfig):
        self.sources = sources
        self.cfg = cfg
        self.errors = []
        self.stats = Counter()

    async def collect(self, edition, seen):
        self.errors = []
        self.stats = Counter()

        async def collect_query(source, query):
            for attempt in range(2):
                try:
                    articles = await source.search(query, edition)
                    self.stats["received"] += len(articles)
                    self.stats["undated"] += sum(item.published_at is None for item in articles)
                    self.stats["outside_window"] += sum(
                        item.published_at is not None
                        and not edition.start <= item.published_at <= edition.scheduled_at
                        for item in articles
                    )
                    return eligible(articles, edition, seen)
                except SourceError as exc:
                    self.errors.append(f"{source.name}:{exc}")
                    if not exc.retryable:
                        break
                except Exception as exc:
                    self.errors.append(f"{source.name}:{type(exc).__name__}")
                    break
                if attempt == 0:
                    await asyncio.sleep(1)
            return []

        collected = []
        for source in self.sources:
            batches = await asyncio.gather(
                *(collect_query(source, query) for query in self.cfg.queries)
            )
            collected = eligible(collected + [item for batch in batches for item in batch], edition, seen)
            if len(collected) >= self.cfg.target_stories:
                break
        self.stats["eligible"] = len(collected)
        return collected[:40]
