"""Signed inbound events, addressed to an existing private subscription only."""

import asyncio
import hashlib
import hmac
import re
import time

from fastapi import APIRouter, HTTPException, Request, Response
from hyperbot import EventQueueFull, Routines, Signal
from hyperbot.core import Model
from pydantic import Field

from utils.configs import EnvConfig

from .private_learning import sensitive
from .private_tasks import INDEX, identity, task_store

router = APIRouter()


class Envelope(Model):
    bot: str = Field(pattern=r"^[1-9][0-9]{0,19}$")
    user: str = Field(pattern=r"^[1-9][0-9]{0,19}$")
    timestamp: int
    event: Signal


@router.post("/api/hyperbot/events", include_in_schema=False)
async def inbound(request: Request):
    key = EnvConfig.PRIVATE_HOOK_SECRET.get_secret_value().encode()
    if len(key) < 32 or not EnvConfig.AGENT_MODULE_ENABLED:
        raise HTTPException(404)
    signature = request.headers.get("x-hyperbot-signature", "")
    if not re.fullmatch("[0-9a-f]{64}", signature):
        raise HTTPException(403)
    data = await parse_body(request, key, signature)
    a = identity(data.bot, data.user)
    async with task_store() as store:
        if a.owner in await store.apply("tasks", INDEX):

            def authorize(access, action, details):
                return access == a and action == "routine_event" and details["topic"] == data.event.topic

            try:
                await Routines(storage=store, authorize=authorize).publish(a, data.event)
            except EventQueueFull:
                raise HTTPException(429, headers={"Retry-After": "900"}) from None
    return Response(status_code=202)


async def parse_body(request, key, signature):
    body = bytearray()
    try:
        async with asyncio.timeout(5):
            async for chunk in request.stream():
                if len(chunk) + len(body) > 16384:
                    raise HTTPException(413)
                body.extend(chunk)
    except TimeoutError:
        raise HTTPException(408) from None
    if not hmac.compare_digest(hmac.new(key, body, hashlib.sha256).hexdigest(), signature):
        raise HTTPException(403)
    try:
        data = Envelope.model_validate_json(body)
    except ValueError:
        raise HTTPException(400) from None
    event = data.event
    if (
        abs(time.time() - data.timestamp) > 300
        or not re.fullmatch(r"hook\.[a-zA-Z0-9_-]{1,48}", event.topic)
        or sensitive(event.model_dump_json())
    ):
        raise HTTPException(400)
    return data
