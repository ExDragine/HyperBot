from typing import Literal

from pydantic import Field

from ..core import Conflict, Key, Model, Text, digest


class Objective(Model):
    id: Key
    revision: int = Field(default=1, ge=1)
    text: Text
    requires: list[Key] = Field(default_factory=list)
    simple: bool = False


class Rule(Model):
    id: Key
    source: Key
    version: Key
    range: Key
    depends_on: list[Key] = Field(default_factory=list)


class Fact(Model):
    source: Key
    version: Key
    range: Key
    status: Literal["verified", "missing", "partial", "conflict", "denied", "transient", "unknown", "revoked"]
    complete: bool = False
    simulated: bool = False
    ref: str = Field(default="", max_length=512)
    summary: str = Field(default="", max_length=512)


class Review(Model):
    passed: bool
    require: list[Key] = Field(default_factory=list)
    reason: str = Field(default="", max_length=512)


class Verdict(Model):
    allowed: bool
    code: str
    missing: list[str] = Field(default_factory=list)
    permit: str | None = None
    mode: Literal["enforce", "shadow"] = "enforce"


def closure(catalog, keys):
    seen = set()
    stack = list(keys)
    while stack:
        key = stack.pop()
        if key not in catalog:
            raise Conflict("unknown requirement")
        if key not in seen:
            stack.extend(catalog[key].depends_on)
            seen.add(key)
    return sorted(seen)


def stamp(s, kind, text):
    return digest(s["binding"], s["revision"], s["seq"], s["required"], s["facts"], kind, text)


def normalize(rule, raw):
    unknown = dict(source=rule.source, version=rule.version, range=rule.range, status="unknown")
    try:
        x = Fact.model_validate(raw)
    except ValueError:
        return unknown
    if (rule.source, rule.version, rule.range) != (x.source, x.version, x.range):
        return unknown
    if x.status == "verified" and (
        not x.complete
        or x.simulated
        or not x.ref.strip()
        or not x.summary.strip()
        or any(c in x.summary + x.ref for c in "\r\n\u2028\u2029")
    ):
        return unknown
    return x.model_dump()


effects = {"publish", "write", "report", "artifact", "goal", "milestone"}


def gate_batch(kinds):
    if set(kinds) - effects - {"read", "ask", "progress"}:
        raise Conflict("unknown intent")
    writes = sum(k in effects for k in kinds)
    if writes > 1 or writes and "read" in kinds:
        raise Conflict("split batch")
