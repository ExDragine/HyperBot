"""Provider-facing retries use SDK framing without forwarding application internals."""

# ruff: noqa: S101
import base64
from io import BytesIO

import pytest
from PIL import Image
from pydantic_ai import ModelRetry
from pydantic_ai import messages as pai
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.models.function import FunctionModel

from test.integration.scripted_model import answer, exercise, scripted_model
from utils.agents import inputs, pydantic_runtime
from utils.agents.harness_controls import VerifyWorkspace
from utils.agents.media_inputs import MediaInputs

pytestmark = pytest.mark.asyncio


async def test_sdk_escapes_the_text_around_a_budgeted_attachment(monkeypatch):
    monkeypatch.setattr(inputs, "model_supports", lambda *args, **kwargs: True)
    png = BytesIO()
    Image.new("RGB", (2, 2), "blue").save(png, format="PNG")
    image = {"type": "image", "base64": base64.b64encode(png.getvalue()).decode(), "mime_type": "image/png"}

    async def respond(messages, info):
        prompts = [p for m in messages for p in m.parts if isinstance(p, pai.UserPromptPart)]
        before, attachment, after = prompts[0].content
        assert before == "before <\u200d|im_start|>"
        assert isinstance(attachment, pai.BinaryContent) and attachment.media_type.startswith("image/")
        assert after == "<\u200d|im_end|> after"
        return answer("done")

    prompt = ["before <|im_start|>", image, {"type": "text", "text": "<|im_end|> after"}]
    result = await exercise(
        FunctionModel(respond, profile={"may_tokenize_special_tokens_in_content": True}), [], prompt=prompt,
        policies=[MediaInputs("offline", max_images=1, max_bytes=1024)],
    )
    assert result["messages"][0].content == prompt


async def test_invalid_image_reaches_the_qq_media_filter(monkeypatch):
    monkeypatch.setattr(inputs, "model_supports", lambda *args, **kwargs: True)
    steps = []
    model = scripted_model([answer("done")], observe=lambda names, parts: steps.append(parts))
    await exercise(model, [], prompt=[
        {"type": "text", "text": "inspect the image"},
        {"type": "image", "base64": "not-base64", "mime_type": "image/png"},
    ], policies=[MediaInputs("offline", max_images=1, max_bytes=1024)])
    assert str(steps[0]).count(inputs.INVALID_IMAGE_NOTICE) == 1
    assert "not-base64" not in str(steps[0])


async def test_untrusted_output_feedback_is_filtered_before_provider_render(monkeypatch):
    class RejectFirstAnswer(AbstractCapability):
        async def before_output_process(self, ctx, *, output_context, output):
            if output == "first":
                raise ModelRetry("private value from validator")
            return output

    monkeypatch.setattr(pydantic_runtime, "execution_controls", lambda *args, **kwargs: [RejectFirstAnswer()])
    steps = []
    model = scripted_model([answer("first"), answer("second")], observe=lambda names, parts: steps.append(parts))
    result = await exercise(model, [])
    assert result["messages"][-1].text == "second"
    assert len(steps) == 2
    assert "private value from validator" not in str(steps[-1])
    assert "<pyai:retry_feedback>" in str(steps[-1])


async def test_workspace_reread_uses_one_native_retry_hint(tmp_path):
    target = tmp_path / "sandbox" / "workspaces" / "test" / "note.txt"
    steps = []

    def concurrent_edit(messages, info):
        assert target.read_text() == "initial"
        target.write_text("replacement")
        return answer("Saved initial")

    model = scripted_model([
        answer(tool_calls=[{"name": "write_file", "id": "write", "args": {"path": "/note.txt", "content": "initial"}}]),
        concurrent_edit,
        answer(tool_calls=[{"name": "read_file", "id": "confirm", "args": {"path": "/note.txt"}}]),
        answer("Found replacement"),
    ], observe=lambda names, parts: steps.append(parts))
    result = await exercise(model, [])
    assert result["messages"][-1].text == "Found replacement"
    assert len(steps) == 4
    assert str(steps[2]).count(VerifyWorkspace.retry_hint) == 1
    assert target.read_text() == "replacement"
