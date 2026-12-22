"""Delivery and budgeting view of a turn. Provider history stays in Pydantic AI."""

from typing import Any, Literal

from pydantic import BaseModel, Field


class TurnMessage(BaseModel):
    """A QQ message or trusted receipt, never a provider replay payload."""

    role: Literal["user", "assistant", "system", "tool"]
    content: str | list
    id: str | None = None
    name: str | None = None
    tool_call_id: str | None = None
    tool_calls: list[dict] = Field(default_factory=list)
    status: Literal["success", "error"] = "success"
    artifact: Any = None
    context_source: str | None = None
    provider: str | None = None
    finish_reason: str | None = None

    @property
    def text(self) -> str:
        if isinstance(self.content, str):
            return self.content
        return "".join(block["text"] for block in self.blocks
                       if isinstance(block, dict) and block.get("type", "text") in {"text", "output_text"}
                       and isinstance(block.get("text"), str))

    @property
    def blocks(self) -> list[dict]:
        parts = [self.content] if isinstance(self.content, str) else self.content
        return [{"type": "text", "text": item} if isinstance(item, str) else item for item in parts]

    @classmethod
    def from_input(cls, value):
        if isinstance(value, cls):
            return value
        if isinstance(value, str):
            return cls(role="user", content=value)
        return cls.model_validate(value)


def reply(text: str) -> TurnMessage:
    return TurnMessage(role="assistant", content=text)
