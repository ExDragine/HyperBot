"""One exact, anonymous public read. Each call gets a new client and a pinned address."""

import asyncio
import json
import re
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
from hyperbot import Denied

from utils.configs import EnvConfig
from utils.http_client import AsyncClient
from utils.markdown_media import PublicFetcher

from .private_learning import sensitive
from .private_tasks import DIRECTORY


def public_url(source: str) -> str:
    if re.fullmatch(r"github:[A-Za-z0-9_-]+/[A-Za-z0-9_][A-Za-z0-9_.-]*", source):
        return f"https://api.github.com/repos/{source[7:]}/releases/latest"
    parsed = urlsplit(source)
    if (
        not source.startswith("https://")
        or not parsed.hostname
        or parsed.port not in {443, None}
        or parsed.username is not None
        or parsed.password is not None
        or not source.isascii()
        or re.search(r"[\s\\?#\x00-\x1f\x7f]", source)
        or sensitive(source)
        or len(source) > 1024
    ):
        raise ValueError("use a public https address without query, credentials or fragment")
    return source


def extract_text(body, mime, github=False):
    kind = mime.partition(";")[0].lower().strip()
    if github or kind.endswith("json"):
        data = json.loads(body)
        if github:
            data = {k: data.get(k) for k in ("name", "tag_name", "published_at", "body", "html_url")}
        text = json.dumps(data, ensure_ascii=False, sort_keys=True)
    elif kind in {"text/plain", "text/calendar", "text/csv"}:
        text = body.decode("utf8")
    elif kind in {
        "text/html",
        "application/xhtml+xml",
        "application/rss+xml",
        "text/xml",
        "application/xml",
        "application/atom+xml",
    }:
        page = BeautifulSoup(body, "html.parser")
        for node in page(["style", "script", "template", "noscript", "svg", "iframe"]):
            node.decompose()
        text = page.get_text(" ", strip=True)
    else:
        raise Denied("unsupported document")
    text = " ".join(text.split())[:12000]
    if not text or sensitive(text):
        raise Denied("unsafe document")
    return text


async def read_public(source, *, browser=False):
    url = public_url(source)
    async with asyncio.timeout(15), AsyncClient(timeout=10, trust_env=False) as client:
        fetcher = PublicFetcher(client, DIRECTORY / "tiles", fake_ip_fallback=EnvConfig.MESSAGE_MEDIA_FAKE_IP_FALLBACK)
        body, mime = await fetcher.get(url, limit=500_000, follow_redirects=False)
        if browser and mime.partition(";")[0].strip().lower() == "text/html":
            return await offline_text(body)
        return await asyncio.to_thread(extract_text, body, mime, source.startswith("github:"))


async def offline_text(body):
    from utils.browser_runtime import get_browser

    browser = await get_browser()
    context = await browser.new_context(
        offline=True, java_script_enabled=False, service_workers="block", accept_downloads=False
    )
    try:
        await context.route("**/*", lambda route: route.abort())
        page = await context.new_page()
        await page.set_content(body.decode("utf8", "replace"), wait_until="domcontentloaded", timeout=5000)
        return " ".join((await page.locator("body").inner_text(timeout=3000)).split())[:12000]
    finally:
        await context.close()
