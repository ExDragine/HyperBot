"""Preference commands, provenance and turn-local selection."""

import re
from typing import Literal

from pydantic import Field

from ..core import Key, Model, Text, digest


class Preference(Model):
    topic: Key
    value: Text = Field(max_length=800)
    terms: list[Key] = Field(default_factory=list)
    channel: Literal["both", "workbench", "dialogue"] = "both"
    expires: float | None = None


class Signal(Preference):
    quote: Text
    opposed: bool = False


def parse_instruction(text):
    text = text.strip()
    if re.search(r"这次|本次|仅此|临时", text):
        return None
    forget = re.fullmatch(r"(?:请)?忘记[，,：:]?\s*(.+)", text)
    if forget:
        return ("forget", forget[1])
    m = re.match(r"^(?:请)?(?:记住|记一下|以后都|从今以后)[，,：:]?\s*(?:以后)?(.+)", text)
    if not m:
        return None
    raw = m[1].strip(" 。")
    parts = re.split(r"时[，, ]*|[：:]", raw, maxsplit=1)
    if len(parts) == 2 and all(parts):
        term = re.split(r"[写做发]", parts[0])[-1] or parts[0]
        return ("remember", Preference(topic=term, value=parts[1], terms=[term]))
    return ("remember", Preference(topic="general", value=raw))


def select(s, text, origin, now, override=()):
    if s.get("paused") or re.search(r"原样|原文|这次|本次|仅此|不要改|逐字", text):
        return []
    options = []
    for row in s.get("memories", {}).values():
        p = Preference.model_validate(row["preference"])
        if (
            p.topic in override
            or p.channel not in ("both", origin)
            or (p.expires is not None and p.expires <= now)
        ):
            continue
        if not all(t.casefold() in text.casefold() for t in p.terms):
            continue
        slot = next(
            (
                k
                for k, v in {
                    "language": "中文|英文|英语|汉语",
                    "length": "简短|详细|简洁|字以内",
                    "order": "顺序|开头|先写",
                }.items()
                if re.search(v, p.value)
            ),
            p.topic,
        )
        options.append((len(p.terms), row["explicit"], slot, p))
    remaining = 800
    out = []
    used = set()
    for size, direct, slot, item in sorted(options, key=lambda v: v[:2], reverse=True):
        if slot in used:
            continue
        used.add(slot)
        if sum(x[:3] == (size, direct, slot) for x in options) > 1:
            continue
        if len(item.value) > remaining:
            continue
        remaining -= len(item.value)
        out.append(item.model_dump())
        if len(out) == 5:
            break
    return out


def consolidate(s, now):
    groups = {}
    for task, row in s.get("turns", {}).items():
        if row["state"] != "completed" or not 0 <= now - row["at"] <= 30 * 86400:
            continue
        for signal in row.get("signals", []):
            pref = {k: v for k, v in signal.items() if k not in ("quote", "opposed")}
            if pref["expires"] is not None and pref["expires"] <= now:
                continue
            key = digest(pref)
            g = groups.setdefault(key, dict(id=key, preference=pref, sources={}, against=False))
            if signal["opposed"]:
                g["against"] = True
            else:
                g["sources"][task] = row["revision"]
    proposals = {}
    for key, g in groups.items():
        if (
            len(g["sources"]) < 2
            or g["against"]
            or key in s.get("resolved", [])
            or g["preference"]["topic"] in s.get("memories", {})
        ):
            continue
        g["proof"] = digest(g)
        proposals[key] = g
    s["proposals"] = proposals
