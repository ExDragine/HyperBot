"""Bind approved candidate data to one exact QQ delivery."""

import hashlib
from dataclasses import asdict

from hyperbot import Denied, Receipt
from hyperbot.core import canonical, digest

from utils.agent_protocol import DeliveryStatus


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
