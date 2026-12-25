# ruff: noqa: S101
"""Exercise QQ input conversion and the actual per-model media budget."""

from datetime import UTC, datetime
from io import BytesIO

import pytest
from PIL import Image

from plugins.agent.adapters.qq import QqMessageAdapter
from utils.agent_context import AgentContext
from utils.agent_protocol import AgentRequest
from utils.agents.media_inputs import MediaInputs
from utils.agents.neutral_core import _current_message
from utils.agents.pydantic_runtime import _ModelInput
from utils.agents.transcript import TurnMessage
from utils.media import inline_media_bytes, resolve_media, standard_media_block


@pytest.fixture(autouse=True)
def _support_media(monkeypatch):
    monkeypatch.setattr("utils.agents.inputs.model_supports", lambda *args, **kwargs: True)


def _png(color, size=2):
    output = BytesIO()
    Image.new("RGB", (size, size), color).save(output, "PNG")
    return output.getvalue()


def _build(*, history=(), max_bytes=4096, max_images=2, **media):
    current = QqMessageAdapter(42).text_message(
        message_id=3, group_id=1, user_id=2, user_name="Bob",
        text="只看我这张", created_at=datetime.now(UTC), **media,
    )
    inbound = AgentRequest("request", current, (), "group-1", frozenset(), "qq")
    messages = [*history, TurnMessage.from_input(_current_message(inbound))]
    request = _ModelInput(messages, TurnMessage(role="system", content="inspect"), [], AgentContext())
    return MediaInputs("test", max_bytes=max_bytes, max_images=max_images).prepare_request(request).messages


def _media(messages):
    return [
        inline[0]
        for message in messages
        if isinstance(message.content, list)
        for block in message.content
        if (inline := inline_media_bytes(block))
    ]


def _history(data):
    return TurnMessage(role="user", content=[standard_media_block(resolve_media(data, "image"))])


def test_current_media_reserves_shared_budget_before_quotes_and_history():
    current, quote, old = map(_png, ("blue", "red", "green"))
    history = [_history(old)]
    result = _build(
        history=history, images=[current], audio=[b"audio"], videos=[b"video"],
        quoted_images=[quote], max_bytes=len(current) + 10, max_images=1,
    )
    assert _media(result) == [current, b"audio", b"video"]
    assert history == [_history(old)]
    assert "只看我这张" in str(result[-1].content)
    assert _media(_build(history=history, images=[current], quoted_images=[quote])) == [current, quote]


def test_remaining_budget_prefers_newest_history_without_changing_message_order():
    older, newer, current = map(_png, ("blue", "red", "green"))
    result = _build(history=[_history(older), _history(newer)], images=[current])
    assert _media(result) == [newer, current]
    assert "媒体未内联" in result[0].content[0]["text"]


def test_oversized_current_image_does_not_exclude_a_smaller_current_image():
    small = _png("blue")
    result = _build(images=[_png("red", 100), small], max_bytes=len(small))
    assert _media(result) == [small]


def test_remote_history_cannot_bypass_inline_budget():
    remote = TurnMessage(role="user", content=[{"type": "image_url", "image_url": "https://example.com/x"}])
    result = _build(history=[remote])
    assert "媒体未内联" in result[0].content[0]["text"]
    assert "https://" not in str(result[0].content)
