"""Exa MCP discovery and result decoding for the news source port."""

import asyncio
import datetime as dt
import hashlib
import json
import re
from urllib.parse import urlsplit

from core.application.news.schemas import Article, canonical_url, compact
from core.application.news.sources import SourceError, publication_time


def _mcp_value(value):
    """Unwrap the common FastMCP tool result containers."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        artifact = value.get("artifact")
        if artifact is not None:
            return _mcp_value(artifact)
        structured = value.get("structured_content")
        if structured is not None:
            return _mcp_value(structured)
        return {key: _mcp_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_mcp_value(item) for item in value]
    artifact = getattr(value, "artifact", None)
    if artifact is not None:
        return _mcp_value(artifact)
    content = getattr(value, "content", None)
    if content is not None:
        return _mcp_value(content)
    if hasattr(value, "model_dump"):
        return _mcp_value(value.model_dump())
    return str(value)


def _mcp_text_items(value):
    pattern = re.compile(
        r"(?ms)(?:^|\n)(?:#+\s*)?\[([^\]]+)\]\((https?://[^)]+)\)(.*?)(?=\n(?:#+\s*)?\[|\Z)"
    )
    linked = pattern.findall(value)
    if linked:
        return [
            {"title": title, "url": url, "text": body, "raw": body}
            for title, url, body in linked
        ]

    labelled = re.compile(
        r"(?ms)(?:^|\n)(?:Title:\s*)?(.+?)\n(?:URL|Link):\s*(https?://\S+)(.*?)(?=\n(?:Title:|URL:|Link:)|\Z)"
    )
    return [
        {"title": title.strip(), "url": url.rstrip("),."), "text": body, "raw": body}
        for title, url, body in labelled.findall(value)
    ]


def _mcp_result_items(value) -> list[dict]:
    """Extract article-like result dictionaries from an MCP response."""
    value = _mcp_value(value)
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except (TypeError, ValueError):
            decoded = None
        if decoded is not None:
            return _mcp_result_items(decoded)
        return _mcp_text_items(value)
    if isinstance(value, list):
        return [article for item in value for article in _mcp_result_items(item)]
    if isinstance(value, dict):
        return _mcp_article_items(value)
    return []


def _mcp_article_items(value: dict) -> list[dict]:
    for key in ("results", "items", "data", "articles"):
        nested = value.get(key)
        if isinstance(nested, (list, dict, str)):
            items = _mcp_result_items(nested)
            if items:
                return items
    if value.get("type") == "text" and isinstance(value.get("text"), str):
        return _mcp_result_items(value["text"])
    if value.get("url") or value.get("link"):
        return [value]
    return []


def _mcp_tool_arguments(tool, query, edition, source_results):
    """Build arguments compatible with both Exa MCP schema spellings."""
    schema = getattr(tool, "args_schema", None)
    fields = schema.get("properties", {}) if isinstance(schema, dict) else getattr(schema, "model_fields", {})
    names = set(fields) if fields else {"query"}
    args = {"query": query}

    def add(value, *candidates):
        for name in candidates:
            if name in names:
                args[name] = value
                return

    add(source_results, "numResults", "num_results", "max_results")
    add("auto", "type")
    add("news", "category", "topic")
    add(edition.start.isoformat(), "startPublishedDate", "start_published_date", "start_date")
    add(edition.scheduled_at.isoformat(), "endPublishedDate", "end_published_date", "end_date")
    add({"text": True}, "contents")
    return args


def _mcp_articles(value, *, provider="exa"):
    """Convert MCP search results to the bounded Article evidence contract."""
    output = []
    now = dt.datetime.now(dt.UTC)
    for item in _mcp_result_items(value):
        try:
            url = canonical_url(str(item.get("url") or item.get("link") or ""))
            title = compact(str(item.get("title") or item.get("name") or ""))[:300]
            highlights = item.get("highlights")
            if isinstance(highlights, list):
                highlights = " ".join(str(part) for part in highlights)
            text = compact(
                str(
                    item.get("text")
                    or item.get("content")
                    or item.get("raw_content")
                    or item.get("snippet")
                    or highlights
                    or item.get("raw")
                    or ""
                )
            )[:6000]
            if len(title) < 1 or len(text) < 40:
                continue
            fingerprint = hashlib.sha256((title + "\n" + text).encode()).hexdigest()
            published = publication_time(
                item.get("publishedDate")
                or item.get("published_date")
                or item.get("published_at")
                or item.get("published")
                or item.get("date")
            )
            if published is None:
                dates = re.findall(
                    r"\b20\d{2}-\d{2}-\d{2}(?:[T ][0-9:.+\-Z]+)?\b"
                    r"|\b(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun),?\s+\d{1,2}\s+"
                    r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+20\d{2}[^\n]*",
                    text,
                    flags=re.IGNORECASE,
                )
                for date_value in dates:
                    published = publication_time(date_value.strip())
                    if published is not None:
                        break
            output.append(
                Article(
                    article_id=hashlib.sha256((url + fingerprint).encode()).hexdigest()[:32],
                    url=url,
                    title=title,
                    text=text,
                    source=urlsplit(url).hostname or provider,
                    provider=provider,
                    published_at=published,
                    fetched_at=now,
                    fingerprint=fingerprint,
                )
            )
        except (TypeError, ValueError):
            continue
    return output


class ExaMcpSource:
    """Use the configured public Exa MCP endpoint when no REST key is set."""

    name = "exa"

    def __init__(self, cfg):
        self.cfg = cfg

    async def _get_tool(self):
        from core.capabilities.mcp_client import native_mcp_function
        try:
            tool = await native_mcp_function("web_search_advanced_exa", "web_search_exa")
        except Exception as exc:
            raise SourceError("mcp_unavailable", retryable=True) from exc
        if tool is None:
            raise SourceError("mcp_tool_missing")
        return tool

    async def search(self, query, edition):
        tool = await self._get_tool()
        args = _mcp_tool_arguments(tool, query, edition, self.cfg.source_results)
        try:
            async with asyncio.timeout(self.cfg.source_timeout):
                result = await tool.call(args)
            return _mcp_articles(result)
        except Exception as exc:
            # Discovery can be repeated. Calling a tool named "search" is not
            # proof that repeating a submitted request is safe.
            raise SourceError(f"mcp_{type(exc).__name__}") from exc
