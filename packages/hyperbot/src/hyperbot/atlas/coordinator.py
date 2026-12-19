from typing import Any
from uuid import uuid4

from ..core import Component, Conflict, Denied, Stale, Unconfirmed, check_payload, digest, invoke
from .models import Decision, ToolReceipt


class TaskComponent(Component):
    _fields: tuple[str, ...] = ()

    async def _db(self, a, fn=None, *, fields=(), item=None):
        if hasattr(self.storage, "task_state"):
            return await self.storage.task_state(a.owner, fn, fields=fields or self._fields, item=item)
        return await self.storage.apply("tasks", a.owner, fn)


class Coordinator(TaskComponent):
    assess: Any
    lookup: Any
    tools: Any
    mode: str

    async def report(self, a, task_id, conversation_id, text="", *, decision=None):
        await self.guard(a, "assess", task_id=task_id)
        fingerprint = digest(
            conversation_id, text, decision.model_dump() if isinstance(decision, Decision) else decision
        )
        check_payload(a, [text, decision.model_dump() if isinstance(decision, Decision) else decision])
        prior = (await self._db(a)).get("reports", {}).get(task_id)
        if prior:
            if prior["input"] != fingerprint:
                raise Conflict("report changed")
            if prior["state"] != "pending":
                return prior
            return await self.reconcile(a, task_id)
        raw = decision or await invoke(
            self.assess, {"input": text, "tools": list(self.tools), "mode": self.mode}
        )
        d = Decision.model_validate(raw)
        check_payload(a, d.model_dump())
        if d.decision == "run" and not d.action:
            raise Conflict("missing action")
        action = d.action if d.decision == "run" and self.mode == "suggest" else None
        key = digest(a.owner, task_id, fingerprint)
        if action:
            if action.tool not in self.tools:
                raise Denied("unregistered tool")
            await self.guard(a, "read", tool=action.tool, arguments=action.arguments, task_id=task_id)
        await self.guard(a, "assess", task_id=task_id)
        record = dict(
            input=fingerprint,
            conversation=conversation_id,
            key=key,
            state="pending" if action else "observed",
            decision=d.model_dump(),
            events=["reported"],
            session=str(uuid4()),
        )

        def reserve(s):
            reports = s.setdefault("reports", {})
            if task_id in reports:
                raise Conflict("concurrent report")
            reports[task_id] = record

        await self._db(a, reserve)
        if not action:
            return record
        return await self._receipt(
            a, task_id, record, await invoke(self.tools[action.tool], action.arguments, key)
        )

    async def _receipt(self, a, task_id, record, raw):
        if raw is None:
            raise Unconfirmed(record["key"])
        receipt = ToolReceipt.model_validate(raw)
        check_payload(a, receipt.model_dump())
        if receipt.key != record["key"]:
            raise Conflict("receipt key")
        await self.guard(
            a,
            "read",
            task_id=task_id,
            tool=record["decision"]["action"]["tool"],
            arguments=record["decision"]["action"]["arguments"],
        )

        def finish(s):
            r = s["reports"][task_id]
            if r["key"] != receipt.key or r["state"] != "pending":
                raise Stale(task_id)
            r["state"] = "completed" if receipt.status == "succeeded" else "failed"
            r["receipt"] = receipt.model_dump()
            r["events"].append(r["state"])
            return r

        return await self._db(a, finish)

    async def inspect(self, a, task_id):
        await self.guard(a, "inspect", task_id=task_id)
        return (await self._db(a)).get("reports", {}).get(task_id)

    async def reconcile(self, a, task_id):
        r = await self.inspect(a, task_id)
        if r["state"] != "pending":
            return r
        action = r["decision"]["action"]
        await self.guard(a, "read", task_id=task_id, tool=action["tool"], arguments=action["arguments"])
        if not self.lookup:
            raise Unconfirmed(r["key"])
        return await self._receipt(a, task_id, r, await invoke(self.lookup, action["tool"], r["key"]))
