"""Delivery and budgeting view of a turn. Provider history stays in Pydantic AI."""

from typing import Any, Literal

from pydantic import BaseModel, Field


class TurnMessage(BaseModel):
    """A QQ message or trusted receipt, never a provider replay payload."""

    type: Literal["human", "ai", "system", "tool"]
    content: str | list
    id: str | None = None
    name: str | None = None
    tool_call_id: str | None = None
    tool_calls: list[dict] = Field(default_factory=list)
    status: Literal["success", "error"] = "success"
    artifact: Any = None
    additional_kwargs: dict = Field(default_factory=dict)
    response_metadata: dict = Field(default_factory=dict)
    usage_metadata: dict | None = None

    @property
    def text(self) -> str:
        if isinstance(self.content, str):
            return self.content
        return "".join(block["text"] for block in self.content_blocks
                       if isinstance(block, dict) and block.get("type", "text") in {"text", "output_text"}
                       and isinstance(block.get("text"), str))

    @property
    def content_blocks(self) -> list[dict]:
        parts = [self.content] if isinstance(self.content, str) else self.content
        return [{"type": "text", "text": item} if isinstance(item, str) else item for item in parts]

    @classmethod
    def from_input(cls, value):
        if isinstance(value, cls):
            return value
        if isinstance(value, str):
            return cls(type="human", content=value)
        if isinstance(value, tuple):
            value = {"role": value[0], "content": value[1]}
        if not isinstance(value, dict):
            value = {k: getattr(value, k) for k in cls.model_fields if hasattr(value, k)}
        role = value.get("role", value.get("type"))
        return cls.model_validate({**value, "type": {"user": "human", "assistant": "ai"}.get(role, role)})


def reply(text: str) -> TurnMessage:
    return TurnMessage(type="ai", content=text)
