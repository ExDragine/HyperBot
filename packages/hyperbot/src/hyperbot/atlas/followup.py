from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

from pydantic import Field, model_validator

from ..core import Conflict, Denied, Key, Model, Stale, Text, check_payload, digest, invoke
from ..core.delivery import submit_once
from .coordinator import TaskComponent
from .routines import count_notice, notice_allowed


class Rule(Model):
    kind: Literal["once", "deadline", "review", "watch"]
    label: Text
    due: float
    target: Key | None = None
    interval: float = Field(default=86400, gt=0)
    until: float | None = None

    @model_validator(mode="after")
    def valid(self):
        if self.kind != "once" and not self.target:
            raise ValueError("target")
        if self.until is not None and self.until < self.due:
            raise ValueError("until")
        return self


def interpret(text, now, tz=None, target=None):
    zone = ZoneInfo(tz) if tz else timezone(timedelta(hours=8))
    local = datetime.fromtimestamp(now, zone)
    m = re.search(
        r"(今天|明天|后天|\d{4}-\d{2}-\d{2})?\s*(上午|下午|晚上)?\s*(\d{1,2})(?:点|[:：])(\d{1,2})?", text
    )
    if not m:
        return {"question": "请提供提醒日期和时间"}
    day, period, hour, minute = m.groups()
    date = (
        datetime.fromisoformat(day).date()
        if day and "-" in day
        else local.date() + timedelta(days={"明天": 1, "后天": 2}.get(day, 0))
    )
    h = int(hour)
    if period in ("下午", "晚上") and h < 12:
        h += 12
    at = datetime(date.year, date.month, date.day, h, int(minute or 0), tzinfo=zone)
    if not day and at <= local:
        at += timedelta(days=1)
    found = re.search(r"(?:JOB|REV)-[A-Z0-9-]+", text)
    target = target or (found[0] if found else None)
    kind = (
        "review"
        if "评审" in text or (target or "").startswith("REV-")
        else "deadline"
        if "逾期" in text or (target or "").startswith("JOB-")
        else "once"
    )
    if kind != "once" and not target:
        return {"question": "请提供跟进对象"}
    return Rule(kind=kind, label=text, due=at.timestamp(), target=target)


class FollowUp(TaskComponent):
    observers: Any
    inbox: Any

    def _notice(self, s, task, status, body, due=0):
        items = s.setdefault("messages", [])
        items.append(
            dict(id=uuid4().hex, task=task, status=status, body=body, due=due, read=False, sent=False)
        )

    async def messages(self, a, unread=False):
        await self.guard(a, "inbox")
        return [
            m
            for m in (await self._db(a)).get("messages", [])
            if m["due"] <= self.clock() and (not unread or not m["read"])
        ]

    async def locate(self, a, id):
        return next((m for m in await self.messages(a) if m["id"] == id), None)

    async def mark_read(self, a, id):
        await self.guard(a, "inbox")

        def mark(s):
            next(m for m in s["messages"] if m["id"] == id)["read"] = True

        await self._db(a, mark)

    async def flush(self, a, message_id=None):
        for msg in await self.messages(a):
            if msg["sent"] or (message_id is not None and msg["id"] != message_id):
                continue

            limited = msg["status"] in {"routine", "suggestion"}
            if limited and not notice_allowed(a.owner, await self._db(a), msg, self.clock()):
                continue

            async def check(msg=msg):
                await self.guard(a, "notify", task_id=msg["task"])

            def validate(s, msg=msg, limited=limited):
                if limited and not notice_allowed(a.owner, s, msg, self.clock()):
                    raise Stale("quiet or revoked")
                if not any(m == msg for m in s["messages"]):
                    raise Stale("notice")

            receipt = await submit_once(
                self.storage, "tasks", a.owner, msg["id"], msg["body"], self.inbox, validate, check
            )

            def sent(s, msg=msg, limited=limited):
                if limited:
                    count_notice(s, self.clock())
                next(m for m in s["messages"] if m["id"] == msg["id"])["sent"] = True

            await self._db(a, sent)
            return receipt

    async def chat(self, a, conversation, text, *, tz=None, target=None):
        await self.guard(a, "follow")
        last = (await self._db(a)).get("continuations", {}).get(conversation, "")
        request = (last + " " + text).strip()
        check_payload(a, request)
        rule = interpret(request, self.clock(), tz, target)
        if isinstance(rule, dict):
            await self._db(a, lambda s: s.setdefault("continuations", {}).update({conversation: request}))
            return rule
        await self._db(a, lambda s: s.setdefault("continuations", {}).pop(conversation, None))
        return await self.preview(a, conversation, rule)

    async def preview(self, a, conversation, rule, *, replace=None, ttl=600):
        await self.guard(a, "follow")
        rule = Rule.model_validate(rule)
        check_payload(a, rule.model_dump())
        id = uuid4().hex
        until = self.clock() + ttl
        signature = digest(a.owner, conversation, id, rule.model_dump(), until, replace)
        draft = dict(
            id=id,
            conversation=conversation,
            rule=rule.model_dump(),
            expires=until,
            signature=signature,
            replace=replace,
            status="draft",
            edge=False,
            version=1,
        )
        await self._db(a, lambda s: s.setdefault("follow", {}).update({id: draft}))
        return draft

    async def confirm(self, a, conversation, id, signature):
        await self.guard(a, "follow_grant", id=id, signature=signature)

        def activate(s):
            row = s["follow"][id]
            if row["conversation"] != conversation or row["signature"] != signature:
                raise Denied("draft mismatch")
            if row["status"] == "active":
                return row
            if row["status"] != "draft" or row["expires"] <= self.clock():
                raise Stale("draft")
            if row["replace"]:
                old = s["follow"][row["replace"]]
                if old["conversation"] != conversation or old["status"] not in ("active", "paused"):
                    raise Conflict("replace")
                old["status"] = "withdrawn"
            row["status"] = "active"
            return row

        return await self._db(a, activate)

    async def revise(self, a, id, action):
        await self.guard(a, "follow", id=id)

        def update(s):
            row = s["follow"][id]
            if action not in {
                "active": ["pause", "withdraw"],
                "draft": ["withdraw"],
                "paused": ["resume", "withdraw"],
            }.get(row["status"], []):
                raise Conflict("transition")
            row["status"] = {"pause": "paused", "resume": "active", "withdraw": "withdrawn"}[action]
            row["version"] += 1

        await self._db(a, update)

    async def followups(self, a):
        await self.guard(a, "follow")
        return list((await self._db(a)).get("follow", {}).values())

    async def observe(self, a, target, version, status, eta=None):
        await self.guard(a, "observe", target=target)

        def update(s):
            table = s.setdefault("observations", {})
            old = table.get(target)
            item = dict(version=version, status=status, eta=eta)
            if old and (old["version"] > version or (old["version"] == version and item != old)):
                raise Stale(target)
            table[target] = item

        await self._db(a, update)

    async def pulse(self, a):
        count = 0
        for row in await self.followups(a):
            r = row["rule"]
            now = self.clock()
            if row["status"] != "active" or r["due"] > now:
                continue
            id = row["id"]
            try:
                await self.guard(a, "follow_run", id=id, signature=row["signature"])
                edge = None
                if r["kind"] == "watch":
                    edge = await invoke(self.observers[r["target"]])
                    if type(edge) is not bool:
                        raise ValueError("observer")
                await self.guard(a, "follow_run", id=id, signature=row["signature"])
            except Denied:
                await self.revise(a, id, "pause")
                continue

            def advance(s, row=row, id=id, r=r, now=now, edge=edge):
                if s["follow"][id] != row:
                    return 0
                if r["until"] is not None and now > r["until"]:
                    row["status"] = "expired"
                else:
                    ob = s.get("observations", {}).get(r["target"], {})
                    status = ob.get("status")
                    if r["kind"] == "once":
                        edge = True
                    if r["kind"] == "deadline":
                        edge = status == "pending" and ob.get("eta") is not None and ob["eta"] <= now
                    if r["kind"] == "review":
                        edge = status == "returned"
                    if r["kind"] == "once" or status in ("resolved", "approved"):
                        row["status"] = "completed"
                    r["due"] += ((now - r["due"]) // r["interval"] + 1) * r["interval"]
                fire = bool(edge and not row["edge"] and row["status"] != "expired")
                if fire:
                    self._notice(s, id, "follow", r["label"])
                row.update(edge=bool(edge), version=row["version"] + 1)
                s["follow"][id] = row
                return int(fire)

            count += await self._db(a, advance)
        return count
