# ruff: noqa: S101

import pytest

from utils.agent_protocol import AgentArtifact


@pytest.mark.asyncio
async def test_webpage_screenshot_exposes_standard_image_block_to_vision_model(load_tool_module, monkeypatch):
    module = load_tool_module("webpage_screenshot")

    async def fake_screenshot(*_args, **_kwargs):
        return b"image-bytes"

    monkeypatch.setattr(module, "screenshot", fake_screenshot)
    monkeypatch.setattr(module, "model_supports", lambda *_args, **_kwargs: True)

    content, artifact = await module.webpage_screenshot("https://example.test")

    assert content[0] == {"type": "text", "text": "网页截图完成: https://example.test"}
    assert content[1]["type"] == "image"
    assert content[1]["base64"]
    assert content[1]["mime_type"] == "image/jpeg"
    assert isinstance(artifact, AgentArtifact)
    assert artifact.kind == "image" and artifact.data == b"image-bytes"


@pytest.mark.asyncio
async def test_webpage_screenshot_keeps_tool_content_text_only_for_non_vision_model(load_tool_module, monkeypatch):
    module = load_tool_module("webpage_screenshot")

    async def fake_screenshot(*_args, **_kwargs):
        return b"image-bytes"

    monkeypatch.setattr(module, "screenshot", fake_screenshot)
    monkeypatch.setattr(module, "model_supports", lambda *_args, **_kwargs: False)

    content, artifact = await module.webpage_screenshot("https://example.test")

    assert content == "网页截图完成: https://example.test"
    assert isinstance(artifact, AgentArtifact)
    assert artifact.kind == "image" and artifact.data == b"image-bytes"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("timed_out", "summary", "kind", "data"),
    [(False, "网页录屏完成", "video", b"recording"), (True, "网站加载超时", "image", b"snapshot")],
)
async def test_recording_returns_video_or_timeout_snapshot(
    load_tool_module, monkeypatch, timed_out, summary, kind, data,
):
    module = load_tool_module("webpage_recording")

    async def record(**_kwargs):
        if timed_out:
            raise module.PageLoadTimeoutError("timeout", b"snapshot")
        return b"recording"

    monkeypatch.setattr(module, "record_video", record)
    content, artifact = await module.webpage_recording("https://example.test")

    assert content.startswith(summary)
    assert isinstance(artifact, AgentArtifact)
    assert artifact.kind == kind and artifact.data == data
