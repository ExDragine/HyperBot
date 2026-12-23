"""Durable, owner-approved routines. Hosts supply read-only sources and independent review."""

from __future__ import annotations

import asyncio
from typing import Literal
from uuid import uuid4

from pydantic import Field, model_validator

from ..core import Conflict, Denied, Key, Model, Stale, Text, check_payload, digest, invoke
from .coordinator import TaskComponent
from .models import Scope


class EventQueueFull(Conflict):
    """The producer must retry later with the same event ID."""


def next_local_time(now, minute, offset, *, weekdays=False, weekday=None):
    """First matching wall-clock minute strictly after now, at a fixed UTC offset."""
    day = int((now + offset * 60) // 86400)
    while True:
        due = day * 86400 + (minute - offset) * 60
        dow = (day + 3) % 7
        if due > now and (not weekdays or dow < 5) and (weekday is None or weekday == dow):
            return due
        day += 1


class Routine(Model):
    scopes: list[Scope] = Field(default_factory=list, max_length=12)
    goal: Text = Field(max_length=1024)
    kind: Literal["interval", "watch", "event"]
    interval: int = Field(default=3600, ge=900, le=604800)
    source: str = Field(default="", max_length=1024)
    contains: str = Field(default="", max_length=80)
    minimum: float | None = None
    project: str = Field(default="", max_length=80)
    bot: str = Field(default="", max_length=80)
    workflow: str = Field(default="", max_length=64)
    at: int | None = Field(default=None, ge=0, lt=1440)
    weekdays: bool = False
    offset: int = Field(default=480, ge=-720, le=840)
    days: int = Field(default=30, ge=1, le=90)

    @model_validator(mode="after")
    def validate_source(self):
        if bool(self.source.strip()) != (self.kind != "interval"):
            raise ValueError("source")
        if self.kind != "event" and (self.contains or self.minimum is not None):
            raise ValueError("event filters")
        if self.weekdays and self.at is None or self.at is not None and self.kind == "event":
            raise ValueError("calendar schedule")
        if bool(self.project) != bool(self.bot) or (self.bot and self.workflow):
            raise ValueError("project and bot required together")
        return self

    def next_due(self, now):
        if self.at is None:
            return now + self.interval
        return next_local_time(now, self.at, self.offset, weekdays=self.weekdays)


class Signal(Model):
    id: Key
    topic: Key
    text: Text = Field(max_length=4096)
    value: float | None = None


class Bulletin(Model):
    notify: bool
    summary: str = Field(default="", max_length=1600)
    quote: str = Field(default="", max_length=300)


class Attention(Model):
    """Local minutes after midnight. Equal endpoints disable quiet hours."""

    start: int = Field(default=1380, ge=0, lt=1440)
    end: int = Field(default=480, ge=0, lt=1440)
    offset: int = Field(default=480, ge=-720, le=840)
    daily: int = Field(default=5, ge=1, le=48)
    cooldown: int = Field(default=900, ge=0, le=86400)
    suggestions: bool = False

    def permits(self, now, last, count, snooze):
        minute = (int(now // 60) + self.offset) % 1440
        quiet = (minute - self.start) % 1440 < (self.end - self.start) % 1440
        return (
            not quiet
            and now >= snooze
            and count < self.daily
            and (last is None or now - last >= self.cooldown)
        )


def _signature(owner, row):
    return digest(
        owner,
        row["id"],
        row["spec"],
        row["until"],
        *([row["preview_binding"]] if "preview_binding" in row else []),
    )


def _valid(owner, row, now):
    return bool(
        row
        and row["status"] == "active"
        and row["until"] > now
        and row["signature"] == _signature(owner, row)
    )


def _day(policy, now):
    return int((now + policy.offset * 60) // 86400)


def _delivery_allowed(state, now):
    policy = Attention.model_validate(state.get("attention", {}))
    count = state.get("notice_count", 0) if state.get("notice_day") == _day(policy, now) else 0
    return policy.permits(now, state.get("last_notice"), count, state.get("snooze", 0))


LIMITED_NOTICES = {"routine", "suggestion", "goal_review"}


def notice_allowed(owner, state, message, now):
    if message["status"] == "goal_review":
        from ..goals import review_current

        return (
            message["due"] <= now < message["due"] + 86400
            and _delivery_allowed(state, now)
            and review_current(state, message)
        )
    row = state.get("routines", {}).get(message["task"])
    if message["status"] == "suggestion":
        return bool(
            state.get("attention", {}).get("suggestions")
            and (
                message["task"] in state.get("interests", {})
                or message["task"] in state.get("initiative", {}).get("offers", {})
            )
            and message["due"] <= now < message["due"] + 86400
            and _delivery_allowed(state, now)
        )
    return bool(
        _valid(owner, row, now)
        and row["version"] == message["revision"]
        and message["due"] <= now < message["due"] + 86400
        and _delivery_allowed(state, now)
    )


def _append_notice(state, owner, notice):
    # Bound repeated deliveries without evicting one-off tasks or their receipts.
    messages = state.setdefault("messages", [])
    messages.append(notice)
    automated = [m["id"] for m in messages if m["status"] in LIMITED_NOTICES]
    if len(automated) > 128:
        remove = set(automated[:-128])
        state["messages"] = [m for m in messages if m["id"] not in remove]
        for key in remove:
            state.get("outbox", {}).pop(digest("tasks", owner, key), None)


def count_notice(s, now):
    day = _day(Attention.model_validate(s.get("attention", {})), now)
    count = s.get("notice_count", 0) if s.get("notice_day") == day else 0
    s.update(notice_count=count + 1, notice_day=day, last_notice=now)


async def _routine_source(row, spec: Routine, read) -> str:
    if spec.kind == "event":
        return row["events"][0]["text"]
    if spec.kind != "watch":
        return ""
    source = await invoke(read, spec.source)
    if not isinstance(source, str) or not source.strip() or len(source) > 12000:
        raise Denied("invalid observation")
    return source


async def _review_observation(
    a, row, spec: Routine, source: str, analyze, verify, recheck, engine
) -> Bulletin | None:
    previous = row.get("snapshot")
    if spec.kind == "watch" and (previous is None or source == previous):
        return None
    if engine is not None and spec.kind != "watch":
        return Bulletin(notify=True, quote=source[:160])

    await recheck()
    packet = {
        "goal": spec.goal,
        "kind": spec.kind,
        "source": spec.source,
        "text": source,
        "previous": previous,
    }
    result = Bulletin.model_validate(await invoke(analyze, packet.copy()))
    check_payload(a, result.model_dump())
    if not result.notify:
        return result
    if not result.summary.strip() or (source and (not result.quote.strip() or result.quote not in source)):
        raise Denied("missing evidence")
    await recheck()
    if await invoke(verify, {**packet, "result": result.model_dump()}) is not True:
        raise Denied("rejected bulletin")
    return result


class Routines(TaskComponent):
    """One lease per job. Only verified results enter the existing Atlas inbox."""

    async def list(self, a):
        await self.guard(a, "routine_read")
        return list((await self._db(a)).get("routines", {}).values())

    async def attention(self, a):
        await self.guard(a, "routine_read")
        return Attention.model_validate((await self._db(a)).get("attention", {}))

    async def configure(self, a, policy: Attention, *, snooze=None):
        await self.guard(a, "routine_manage")
        policy = Attention.model_validate(policy)

        def update(state):
            state["attention"] = policy.model_dump()
            if not policy.suggestions:
                state.pop("interests", None)
                state.pop("initiative", None)
                state["messages"] = [m for m in state.get("messages", []) if m["status"] != "suggestion"]
            if snooze is not None:
                state["snooze"] = self.clock() + max(0, min(int(snooze), 604800))

        await self._db(a, update)

    async def active_now(self, a, seconds=120):
        await self.guard(a, "routine_read")

        def defer(state):
            state["snooze"] = max(state.get("snooze", 0), self.clock() + min(seconds, 600))

        state = await self._db(a)
        if self.live(state) or state.get("attention", {}).get("suggestions"):
            await self._db(a, defer)

    def live(self, state):
        if any(
            (g.get("schedule") or g.get("watch")) and g["status"] == "active"
            for g in state.get("goals", {}).values()
        ):
            return True
        if state.get("initiative") and state.get("attention", {}).get("suggestions"):
            return True
        if state.get("attention", {}).get("suggestions") and any(
            len(entry["turns"]) >= 2 and not entry.get("offered") and self.clock() - entry["last"] < 604800
            for entry in state.get("interests", {}).values()
        ):
            return True
        return any(
            r["status"] == "active" and r["until"] > self.clock() for r in state.get("routines", {}).values()
        )

    async def propose(self, a, spec: Routine):
        data = Routine.model_validate(spec).model_dump()
        check_payload(a, data)
        await self.guard(a, "routine_propose", spec=data)
        now = self.clock()
        row = dict(
            id=uuid4().hex,
            spec=data,
            status="draft",
            expires=now + 600,
            until=now + data["days"] * 86400,
            version=1,
            due=now,
            failures=0,
            events=[],
            seen=[],
            runs=0,
        )
        row["signature"] = _signature(a.owner, row)

        def add(s):
            if data["bot"] or data["workflow"]:
                from ..runtime.runs import bind, profile

                row["preview_binding"] = bind(s, data["project"], data["bot"], data["workflow"])
                if data["workflow"]:
                    data["scopes"] = s["workflows"][data["workflow"]]["spec"].get("scopes", [])
                elif not data["scopes"]:
                    data["scopes"] = profile(s, data["project"], data["bot"]).get("scopes", [])
                row["signature"] = _signature(a.owner, row)
            rows = s.setdefault("routines", {})
            for k, item in list(rows.items()):
                if item["until"] <= now or (item["status"] == "draft" and item["expires"] <= now):
                    del rows[k]
            if len(rows) >= 24:
                raise Conflict("routine limit")
            rows[row["id"]] = row
            return row

        return await self._db(a, add)

    async def manage(self, a, key, action, *, signature=None):
        await self.guard(a, "routine_manage", id=key, operation=action, signature=signature)

        def change(s):
            from ..runtime.runs import expire_links

            expire_links(s, key, action, self.clock())
            rows = s["routines"]
            row = rows[key]
            if action == "delete":
                del rows[key]
                s["messages"] = [
                    m for m in s.get("messages", []) if m["task"] != key or m["status"] != "routine"
                ]
                return
            required = {"confirm": "draft", "pause": "active", "resume": "paused"}
            now = self.clock()
            if row["status"] != required.get(action) or row["until"] <= now:
                raise Conflict("routine transition")
            if action == "confirm" and (signature != row["signature"] or now >= row["expires"]):
                raise Stale("draft")
            if row["signature"] != _signature(a.owner, row):
                raise Denied("grant changed")
            rule = Routine.model_validate(row["spec"])
            if action == "confirm" and (rule.bot or rule.workflow):
                from ..runtime.runs import bind

                row["binding"] = bind(s, rule.project, rule.bot, rule.workflow)
                if row["binding"] != row.get("preview_binding"):
                    raise Stale("role changed after preview")
            row.update(
                status="paused" if action == "pause" else "active",
                version=row["version"] + 1,
                failures=0,
                lease=None,
                due=rule.next_due(now) if rule.at is not None else now,
            )

        await self._db(a, change)

    async def publish(self, a, signal: Signal):
        """Only a trusted host may route an authenticated event to a specific owner."""
        event = Signal.model_validate(signal)
        check_payload(a, event.model_dump())
        await self.guard(a, "routine_event", topic=event.topic)

        def enqueue(s):
            from ..goal_events import publish_goals

            count = publish_goals(s, event, self.clock())
            for row in s.get("routines", {}).values():
                spec = row["spec"]
                if (
                    not _valid(a.owner, row, self.clock())
                    or spec["kind"] != "event"
                    or spec["source"] != event.topic
                ):
                    continue
                if spec["contains"].casefold() not in event.text.casefold() or event.id in row["seen"]:
                    continue
                if spec["minimum"] is not None and (event.value is None or event.value < spec["minimum"]):
                    continue
                if len(row["events"]) >= 16:
                    raise EventQueueFull("pending events")
                row["events"].append(event.model_dump())
                row["seen"] = [*row["seen"][-127:], event.id]
                count += 1
            return count

        return await self._db(a, enqueue)

    def deliverable(self, owner, state, message):
        return notice_allowed(owner, state, message, self.clock())

    async def tick(self, a, *, read=None, analyze=None, verify=None, engine=None):
        """Advance at most one eligible job. A missed period never creates a catch-up burst."""
        now = self.clock()
        rows = sorted(await self.list(a), key=lambda x: x["due"])
        for row in rows:
            if (
                not _valid(a.owner, row, now)
                or row["due"] > now
                or (row.get("lease") and row["leased_until"] > now)
            ):
                continue
            spec = Routine.model_validate(row["spec"])
            if spec.kind == "event" and not row["events"]:
                continue
            return await self._run(a, row, spec, read, analyze, verify, engine)
        return None

    async def _claim_routine(self, a, row, token):
        key = row["id"]

        def claim(s):
            current = s.get("routines", {}).get(key)
            if current != row or not _valid(a.owner, current, self.clock()):
                return False
            current.update(lease=token, leased_until=self.clock() + 120)
            return True

        return await self._db(a, claim)

    def _fail_routine(self, item):
        item["failures"] += 1
        item.update(lease=None, due=self.clock() + min(3600, 300 * item["failures"]))
        if item["failures"] >= 3:
            item["status"] = "paused"

    async def _prepare_notice(self, a, row, spec, source, result, engine, recheck):
        prepared = None
        await recheck()
        if engine is not None and result and result.notify:
            if engine.storage is not self.storage:
                raise Conflict("shared storage required")
            prepared = await engine.prepare_routine(a, row, spec, source, result)
            await recheck()
        return prepared

    async def _run(self, a, row, spec, read, analyze, verify, engine):
        key, token = row["id"], uuid4().hex

        async def check():
            await self.guard(a, "routine_run", id=key, signature=row["signature"], spec=spec.model_dump())

        await check()
        if not await self._claim_routine(a, row, token):
            return None

        def current(s):
            item = s.get("routines", {}).get(key)
            if (
                not _valid(a.owner, item, self.clock())
                or item.get("lease") != token
                or item["leased_until"] <= self.clock()
            ):
                raise Stale("routine lease")
            return item

        async def recheck():
            await check()
            current(await self._db(a))

        try:
            async with asyncio.timeout(100):
                await recheck()
                source = await _routine_source(row, spec, read)
                check_payload(a, source)
                result = await _review_observation(a, row, spec, source, analyze, verify, recheck, engine)
                prepared = await self._prepare_notice(a, row, spec, source, result, engine, recheck)
        except Exception:

            def failed(s):
                self._fail_routine(current(s))

            await self._db(a, failed)
            raise

        def finish(s):
            return self._settle_routine(s, a, current(s), spec, source, result, engine, prepared)

        return await self._db(a, finish)

    def _settle_routine(self, s, a, item, spec, source, result, engine, prepared):
        """Advance the schedule and enqueue the notice in one storage transaction."""
        now = self.clock()
        if spec.kind == "event":
            item["events"].pop(0)
        if spec.kind == "watch":
            item["snapshot"] = source
        item.update(lease=None, due=spec.next_due(now), runs=item["runs"] + 1, failures=0, last_run=now)
        if not result or not result.notify:
            return False
        fingerprint = digest(result.summary, result.quote)
        if spec.kind == "watch" and item.get("last_result") == fingerprint:
            return False
        item["last_result"] = fingerprint
        if prepared is not None:
            return engine.agent.enqueue(s, prepared)
        body = result.summary
        if source:
            body += f"\n{spec.source} · {result.quote}"
        _append_notice(
            s,
            a.owner,
            dict(
                id=uuid4().hex,
                task=item["id"],
                status="routine",
                revision=item["version"],
                body=body,
                due=now,
                read=False,
                sent=False,
            ),
        )
        return True

    async def interest(self, a, recommendation: Routine, *, receipt):
        """Count consented observations from different delivered turns, never raw conversation text."""
        await self.guard(a, "interest_record", turn=receipt.key)
        if not receipt.confirmed:
            raise Denied("unconfirmed")
        spec = Routine.model_validate(recommendation).model_dump()
        check_payload(a, spec)
        key = digest(a.owner, spec)[:12]
        now = self.clock()

        def save(s):
            if not s.get("attention", {}).get("suggestions"):
                return
            items = s.setdefault("interests", {})
            if key not in items and len(items) >= 20:
                del items[min(items, key=lambda k: items[k]["last"])]
            row = items.setdefault(key, dict(spec=spec, turns=[], last=now))
            if now - row["last"] > 7 * 86400:
                row["turns"] = []
                row.pop("offered", None)
            if receipt.key not in row["turns"]:
                row["turns"] = [*row["turns"][-2:], receipt.key]
                row["last"] = now

        await self._db(a, save)

    async def interests(self, a):
        await self.guard(a, "routine_read")
        s = await self._db(a)
        if not s.get("attention", {}).get("suggestions"):
            return {}
        return {k: v for k, v in s.get("interests", {}).items() if self.clock() - v["last"] < 7 * 86400}

    async def suggest(self, a, *, render):
        await self.guard(a, "interest_suggest")
        now = self.clock()
        state = await self._db(a)
        if not _delivery_allowed(state, now) or now - state.get("suggested", -86400) < 86400:
            return None
        for key, entry in (await self.interests(a)).items():
            spec = entry["spec"]
            if len(entry["turns"]) < 2 or entry.get("offered"):
                continue
            if any(
                row["spec"]["source"] == spec["source"] and row["until"] > now and row["status"] != "draft"
                for row in state.get("routines", {}).values()
            ):
                continue
            body = await invoke(render, key, Routine.model_validate(spec))
            check_payload(a, body)
            await self.guard(a, "interest_suggest")

            def save(s, key=key, entry=entry, body=body):
                if (
                    s.get("interests", {}).get(key) != entry
                    or not s.get("attention", {}).get("suggestions")
                    or now - s.get("suggested", -86400) < 86400
                    or not _delivery_allowed(s, now)
                ):
                    return
                s["interests"][key]["offered"] = True
                s["suggested"] = now
                _append_notice(
                    s,
                    a.owner,
                    dict(
                        id=uuid4().hex,
                        task=key,
                        status="suggestion",
                        body=body,
                        due=now,
                        read=False,
                        sent=False,
                    ),
                )

            return await self._db(a, save)
        return None
