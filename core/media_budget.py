"""Bound inline media without mutating persisted messages."""

from dataclasses import dataclass


@dataclass(slots=True)
class InlineMediaBudget:
    remaining_bytes: int
    remaining_images: int

    def take(self, data: bytes, kind: str) -> bool:
        if len(data) > self.remaining_bytes or (kind == "image" and self.remaining_images <= 0):
            return False
        self.remaining_bytes -= len(data)
        if kind == "image":
            self.remaining_images -= 1
        return True
