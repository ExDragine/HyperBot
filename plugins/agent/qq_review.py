"""Bind approved candidate data to one exact QQ delivery."""

import hashlib
from dataclasses import asdict

from hyperbot import Denied, Receipt, ResearchSupervisor, Unconfirmed
from hyperbot.core import canonical, digest

from utils.agent_protocol import DeliveryStatus
from utils.agents.context_tokens import text_tokens
from utils.configs import EnvConfig
from utils.llm_factory import catalog_model_profile
from utils.providers import infer_adapter


def private_review_input_limit() -> int:
    """Budget the serialized packet, leaving room for instructions, schema and output."""
    model = EnvConfig.DECISION_MODEL
    profile = catalog_model_profile(model, infer_adapter(model)) or {}
    window = profile.get("max_input_tokens")
    configured = EnvConfig.PRIVATE_REVIEW_INPUT_TOKENS
    if not window:
        return configured or 8192
    reserve = min(2048, window // 2)
    return min(configured or 32768, window - reserve)


def envelope(target, response):
    """Bind the sanitized text, references, media and destination to the same permit."""
    return canonical(
        {
            "target": digest(asdict(target)),
            "text": response.text,
            "citations": [asdict(c) for c in response.citations],
            "artifacts": [
                {
                    "kind": x.kind,
                    "mime": x.mime_type,
                    "name": x.name,
                    "caption": x.caption,
                    "location": digest(x.url, x.path),
                    "sha256": hashlib.sha256(x.data).hexdigest(),
                }
                for x in response.artifacts
            ],
        }
    )


class ApprovedChannel:
    """Keep the full QQ receipt even when only part of a reply arrived."""

    def __init__(self, delivery, target, response):
        self.delivery, self.target, self.response = delivery, target, response
        self.receipt = None

    async def send(self, body, key):
        if body != envelope(self.target, self.response):
            raise Denied("changed QQ payload")
        self.receipt = await self.delivery.send(self.target, self.response)
        return Receipt(key=key, confirmed=self.receipt.status == DeliveryStatus.DELIVERED)

    async def lookup(self, key):
        return None  # QQ has no reliable lookup for an interrupted send.


def evidence(rule, task_id, observations):
    rows = list(dict.fromkeys(observations))
    summary = " ".join(" | ".join(rows).split())[:512]
    return {
        **{k: rule[k] for k in ("source", "range", "version")},
        "status": "verified" if summary else "missing",
        "complete": bool(summary),
        "summary": summary,
        "ref": digest(task_id, rows),
    }


class ReviewGate:
    """Bind a single accepted result to its owner, task, destination and receipt."""

    def __init__(self, access, target, authorize, reviewer, reader, pool, *, input_limit=None, timeout=None):
        self.access, self.target = access, target
        self.supervisor = ResearchSupervisor(
            authorize=authorize,
            reviewer=reviewer,
            readers={"turn": reader},
            review_input_limit=input_limit,
            deadline=timeout if timeout is not None else 15,
            wait=timeout if timeout is not None else 15,
            total_wait=timeout if timeout is not None else 20,
            pool=pool,
            count_tokens=lambda text: text_tokens(text, EnvConfig.DECISION_MODEL),
        )
        self.revision = 1
        self.reset()

    def revise(self):
        """Review a corrected candidate independently, invalidating the old permit."""
        self.reset()
        self.revision += 1

    def reset(self):
        self.session = self.permit = self.task_id = None

    async def check(self, task_id, objective, body, source):
        self.reset()
        rules = [{"id": "turn", "source": source, "version": "1", "range": task_id}] if source else []
        session = await self.supervisor.open(
            self.access,
            {
                "id": task_id, "revision": self.revision, "text": objective,
                "simple": not rules, "requires": [r["id"] for r in rules],
            },
            rules,
        )
        verdict = await session.review_candidate(body)
        if verdict.allowed and verdict.permit:
            self.session, self.permit, self.task_id = session, verdict.permit, task_id
        return verdict

    async def send(self, delivery, target, response):
        if self.session is None or not self.permit or target != self.target:
            raise Denied("missing QQ permit")
        channel = ApprovedChannel(delivery, target, response)
        try:
            await self.session.commit(envelope(target, response), self.permit, self.task_id, channel)
        except Unconfirmed:
            if channel.receipt is None:
                raise
        if channel.receipt is None:
            raise Denied("missing QQ receipt")
        return channel.receipt
