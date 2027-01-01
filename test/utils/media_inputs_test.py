# ruff: noqa: S101
"""Exercise QQ input conversion and the actual per-model media budget."""

from datetime import UTC, datetime
from io import BytesIO

import pytest
from PIL import Image
from pydantic_ai import messages as pai

from core.adapters.milky.bindings.qq import QqMessageAdapter
from core.application.neutral_core import _current_message
from core.contracts import AgentRequest
from core.contracts.transcript import TurnMessage
from core.media import resolve_media, standard_media_block
from core.runtime.media_inputs import MediaInputs
from core.runtime.pydantic_messages import input_messages


@pytest.fixture(autouse=True)
def _support_media(monkeypatch):
    monkeypatch.setattr("core.runtime.inputs.model_supports", lambda *args, **kwargs: True)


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
    policy = MediaInputs("test", max_bytes=max_bytes, max_images=max_images)
    result = policy.prepare_messages(input_messages(messages))
    return [part for message in result for part in message.parts]


def _media(messages):
    return [
        block.data
        for message in messages
        if isinstance(message, (pai.UserPromptPart, pai.ToolReturnPart)) and isinstance(message.content, list)
        for block in message.content
        if isinstance(block, pai.BinaryContent)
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
    assert "媒体未内联" in result[0].content[0]


def test_oversized_current_image_does_not_exclude_a_smaller_current_image():
    small = _png("blue")
    result = _build(images=[_png("red", 100), small], max_bytes=len(small))
    assert _media(result) == [small]


def test_remote_history_cannot_bypass_inline_budget():
    remote = TurnMessage(role="user", content=[{"type": "image_url", "image_url": "https://example.com/x"}])
    result = _build(history=[remote])
    assert "媒体未内联" in result[0].content[0]
    assert "https://" not in str(result[0].content)


def test_native_budget_preserves_signed_responses_and_only_copies_edited_parts():
    image = pai.BinaryContent(_png("blue"), media_type="image/png", vendor_metadata={"detail": "low"})
    older = pai.UserPromptPart(["inspect", image])
    delta = pai.ModelSettingsDeltaPart(settings={})
    prompt = pai.ModelRequest(parts=[delta, older], run_id="first", metadata={"trace": "local"})
    signed = pai.ModelResponse(parts=[pai.ThinkingPart("reasoning", signature="signed")])
    receipt = pai.ToolReturnPart("read_file", [image], "ref", answered_by="operator")
    latest = pai.ModelRequest(parts=[receipt], instructions="read only")
    history = [prompt, signed, latest]
    policy = MediaInputs("test", max_images=1, max_bytes=len(image.data))

    for _ in range(2):
        first, response, last = policy.prepare_messages(history)
        assert response is signed and last is latest and last.parts[0] is receipt
        assert first is not prompt and first.parts[0] is delta
        assert first.run_id == "first" and first.metadata == prompt.metadata
        assert "媒体未内联" in str(first.parts[1].content)
        assert _media(first.parts) == [] and _media(last.parts) == [image.data]
        assert receipt.content[0].vendor_metadata == {"detail": "low"}
    assert prompt.parts[1] is older and older.content[1] is image


def test_native_budget_limits_scalar_files_and_never_fetches_urls():
    pdf = pai.BinaryContent(b"%PDF-1.7", media_type="application/pdf")
    result = pai.ToolReturnPart("read_file", pdf, "file", answered_by="operator")
    remote = pai.UserPromptPart([pai.ImageUrl("https://example.org/large.png")])
    request = pai.ModelRequest(parts=[result, remote])
    policy = MediaInputs("test", max_images=4, max_bytes=len(pdf.data) - 1)
    bounded, = policy.prepare_messages([request])
    file, prompt = bounded.parts
    assert file.tool_call_id == "file" and file.answered_by == "operator"
    assert "媒体未内联" in file.content and "媒体未内联" in str(prompt.content)
    assert "https://" not in str(prompt.content)
    assert result.content is pdf and remote.content[0].url.endswith("large.png")
