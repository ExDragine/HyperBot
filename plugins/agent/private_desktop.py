"""Operator-provisioned per-owner sessions. No login secrets or arbitrary endpoints in chat."""

import asyncio
import json
import os
import re
import tomllib
from typing import Literal
from urllib.parse import urlsplit

from hyperbot import BrowserAction, Denied
from hyperbot.core import digest
from pydantic import BaseModel, ConfigDict, Field
from pydantic_ai.computer_use import Click, PressKeys, Scroll
from pydantic_ai_harness.computer_use import DisplayAction, UnsupportedActionError

from utils.http_client import AsyncClient

from .private_learning import sensitive
from .private_sources import extract_text
from .private_tasks import DIRECTORY


def profile(a):
    data = tomllib.loads((DIRECTORY.parent / "computers.toml").read_text(encoding="utf8"))
    owner = a.identity.realm_id + ":" + a.identity.actor_id
    profiles = data["owners"]
    row = profiles[owner]
    if row.get("cdp") and sum(p.get("cdp") == row["cdp"] for p in profiles.values()) != 1:
        raise Denied("shared browser")
    return row


class Desktop(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["observe", "click", "scroll", "key", "login", "takeover", "screen"]
    url: str
    x: int = Field(default=0, ge=0, le=5000)
    y: int = Field(default=0, ge=0, le=5000)
    value: str = Field(default="", max_length=80)


def secure(url):
    target = urlsplit(url)
    if target.scheme != "https" or not target.hostname or target.username is not None or target.fragment:
        raise Denied("untrusted endpoint")


async def settings(a, kind, payload):
    config = await asyncio.to_thread(profile, a)
    if kind in {"browser", "desktop"}:
        if kind == "browser":
            action = BrowserAction.model_validate_json(payload)
        else:
            action = BrowserAction(action="snapshot", url=Desktop.model_validate_json(payload).url)
        action.validate_origin(config["origins"])
        if urlsplit(config["cdp"]).scheme != "wss":
            raise Denied("secure remote session required")
        target = {k: config.get(k) for k in ("cdp", "origins", "vault")}
    else:
        alias, _, body = payload.partition(" ")
        target = config["publish"] if kind == "publish" else config["connectors"][alias]
        secure(target["url"])
        if body and target.get("method", "GET") != "POST":
            raise Denied("read-only alias")
    return digest(a.owner, target), target


def secret(ref):
    if not re.fullmatch(r"HYPERBOT_[A-Z0-9_]+", ref):
        raise Denied("secret reference")
    return os.environ[ref]


async def credential(client, target):
    if oauth := target.get("oauth"):
        secure(oauth["endpoint"])
        result = await client.post(
            oauth["endpoint"],
            data={
                "grant_type": "refresh_token",
                "client_id": oauth["client_id"],
                "client_secret": secret(oauth["client_secret_ref"]),
                "refresh_token": secret(oauth["refresh_ref"]),
            },
            follow_redirects=False,
        )
        if result.status_code != 200:
            raise Denied("authorization expired")
        return result.json()["access_token"]
    if ref := target.get("bearer_ref"):
        return secret(ref)
    return target.get("bearer", "")


async def request(target, body=None, *, check=None):
    async with AsyncClient(timeout=12, trust_env=False) as client:
        token = await credential(client, target)
        headers = {"Authorization": "Bearer " + token} if token else {}
        kwargs = {"json": body} if body is not None else {}
        if check is not None:
            await check()
        async with client.stream(
            "POST" if kwargs else "GET", target["url"], headers=headers, follow_redirects=False, **kwargs
        ) as response:
            if not 200 <= response.status_code < 300:
                raise Denied("connector unavailable")
            data = bytearray()
            async for block in response.aiter_bytes():
                data.extend(block)
                if len(data) > 500_000:
                    raise Denied("connector size")
            if not data:
                return f"HTTP {response.status_code}"
            text = await asyncio.to_thread(extract_text, bytes(data), response.headers.get("content-type", ""))
            if sensitive(text) or token and token in text:
                raise Denied("connector secret")
            return text


KEYS = {"Tab": "tab", "Enter": "enter", "Escape": "escape", "ArrowUp": "up", "ArrowDown": "down", "Space": "space"}
PLAYWRIGHT_KEYS = {v: k for k, v in KEYS.items()}


class PrivateDisplay:
    """A single, already authorized tab implementing Harness ComputerUse.Display."""

    def __init__(self, page, url):
        self.page, self.url = page, url

    def check(self):
        if self.page.url != self.url:
            raise Denied("page changed")

    async def display_size(self) -> tuple[int, int]:
        self.check()
        w, h = await self.page.evaluate("[innerWidth, innerHeight]")
        return w, h

    async def screenshot(self) -> bytes:
        self.check()
        data = await self.page.screenshot(
            type="png", scale="css", mask=[self.page.locator("input,textarea,[contenteditable],iframe")], timeout=4000
        )
        self.check()
        return data

    async def act(self, action: DisplayAction) -> None:
        self.check()
        match action:
            case Scroll(direction=direction, amount=600, x=None, y=None, modifiers=()) if direction in {"up", "down"}:
                await self.page.mouse.wheel(0, -600 if direction == "up" else 600)
            case Click(x=int(x), y=int(y), button="left", count=1, modifiers=()) if 0 <= x <= 5000 and 0 <= y <= 5000:
                await self.page.mouse.click(x, y)
            case PressKeys(keys=(key,), repeat=1) if key in PLAYWRIGHT_KEYS:
                await self.page.keyboard.press(PLAYWRIGHT_KEYS[key])
            case _:
                raise UnsupportedActionError("unsupported private display action")


async def desktop(page, action, target):
    display = PrivateDisplay(page, action.url)
    display.check()
    if action.action == "screen":
        return await display.screenshot()
    if action.action == "takeover":
        raise Denied("requires interactive pause")
    if action.action == "login":
        entry = (target["vault"] or {})[action.value]
        if entry["url"] != page.url:
            raise Denied("wrong login page")
        field = page.locator('input[type="password"]')
        await field.fill(secret(entry["secret_ref"]), timeout=4000)
        return "已按引用填写，未提交。"
    if action.action == "scroll":
        await display.act(Scroll(direction="up" if action.value == "up" else "down", amount=600))
    elif action.action == "click":
        await display.act(Click(x=action.x, y=action.y))
    elif action.action == "key":
        try:
            await display.act(PressKeys(keys=(KEYS[action.value],)))
        except (KeyError, UnsupportedActionError) as exc:
            raise Denied("unsupported key") from exc
    if page.url != action.url:
        return "页面已变化，须重新确认。"
    return await _controls(page, action.url)


async def _controls(page, url):
    boxes = await page.locator('button,a,input,select,[role="button"]').evaluate_all(
        """els => els.slice(0,50).map(el=>{const r=el.getBoundingClientRect(); return [el.tagName,(el.innerText||el.ariaLabel||el.placeholder||'').slice(0,80), Math.round(r.x+r.width/2),Math.round(r.y+r.height/2)]})"""
    )
    if page.url != url:
        raise Denied("page changed")
    return json.dumps(boxes, ensure_ascii=False)[:8000]


async def run(a, op):
    signature, target = await settings(a, op.kind, op.payload)
    if signature != op.runtime:
        raise Denied("configuration changed")
    if op.kind in {"browser", "desktop"}:
        from playwright.async_api import async_playwright

        async with async_playwright() as client:
            browser = await client.chromium.connect_over_cdp(target["cdp"], timeout=8000)
            (context,) = browser.contexts
            (page,) = context.pages
            if op.kind == "desktop":
                result = await desktop(page, Desktop.model_validate_json(op.payload), target)
            else:
                result = await BrowserAction.model_validate_json(op.payload).perform(page, target["origins"])
            for entry in (target.get("vault") or {}).values():
                if isinstance(result, str) and secret(entry["secret_ref"]) in result:
                    raise Denied("credential in output")
            return result
    body = op.payload.partition(" ")[2]
    if target.get("method", "GET") == "POST" and not body:
        raise Denied("expected body")
    return await request(target, json.loads(body) if body else None)


async def preview(html, *, capture=False):
    from utils.browser_runtime import get_browser

    browser = await get_browser()
    context = await browser.new_context(offline=True, service_workers="block", accept_downloads=False)
    errors = []
    try:
        await context.route("**/*", lambda route: route.abort())
        page = await context.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)[:200]))
        await page.set_content(
            "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; form-action 'none'; base-uri 'none'\">"
            + html,
            wait_until="domcontentloaded",
            timeout=4000,
        )
        if capture:
            return await page.screenshot(type="png", timeout=4000)
        body = await page.locator("body").inner_text(timeout=3000)
        return json.dumps({"title": await page.title(), "text": body[:3000], "errors": errors[:5]}, ensure_ascii=False)
    finally:
        await context.close()


async def deploy(a, row, signature):
    current, target = await settings(a, "publish", row["id"])
    if current != signature:
        raise Denied("destination changed")
    report = json.loads(await preview(row["content"]))
    if report["errors"]:
        raise Denied("app preview failed")
    return await request(target, {k: row[k] for k in ("id", "version", "content", "hash", "name")})
