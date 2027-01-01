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
from pydantic_ai_harness.file_system import FileReadEvent

from core.runtime import inputs, pydantic_runtime
from core.runtime.harness_compaction import ClampPlainReplies, FilePageCompaction
from core.runtime.harness_controls import VerifyWorkspace
from core.runtime.media_inputs import MediaInputs
from test.integration.scripted_model import answer, exercise, scripted_model

pytestmark = pytest.mark.asyncio


async def test_file_page_evidence_ignores_failed_missing_and_ambiguous_reads():
    pages = FilePageCompaction(None)
    history = []
    for key, revision, outcome in (
        ("old", "aaaa", "success"), ("new", "bbbb", "success"), ("failed", "aaaa", "failed"),
        ("missing", "", "success"), ("reused", "aaaa", "success"), ("reused", "aaaa", "success"),
    ):
        if revision:
            await pages.read(None, FileReadEvent(
                tool_call_id=key, tool_name="read_file", path="note.md", root_dir="/", content_hash=revision,
            ))
        result = f"[note.md | 1 lines | hash:{revision}]\n1 evidence" if revision else "Path not found: note.md"
        history.append(pai.ModelResponse(parts=[pai.ToolCallPart("read_file", {"path": "/note.md"}, key)]))
        history.append(pai.ModelRequest(parts=[pai.ToolReturnPart("read_file", result, tool_call_id=key, outcome=outcome)]))
    keys = pages._page_keys(history)
    assert set(keys) == {"old", "new"} and keys["old"] != keys["new"]


async def test_clamp_only_changes_unannotated_model_text():
    text = "marker" * 3000
    clamp = ClampPlainReplies(max_part_chars=16000, clamp_tool_call_args=False)
    tool = pai.ToolCallPart("lookup", {"query": text}, "id")
    plain = pai.ModelResponse(parts=[pai.TextPart(text), tool], provider_details={"finish_reason": "tool_calls"})
    signed = pai.ModelResponse(parts=[pai.TextPart(text)], provider_details={"deepseek_content": []})
    annotated = pai.ModelResponse(parts=[pai.TextPart(text, provider_details={"annotations": [{"url": "x"}]})])
    prompt = pai.ModelRequest(parts=[pai.UserPromptPart(text)])
    shortened, *protected = await clamp.compact([plain, signed, annotated, prompt], None)
    assert len(shortened.parts[0].content) < len(text) and shortened.parts[1] is tool
    assert plain.parts[0].content == text and protected == [signed, annotated, prompt]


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


async def test_suspended_request_redacts_structured_secrets_and_keeps_native_parts():
    from core.contracts.agent_context import AgentContext
    from core.contracts.transcript import TurnMessage

    context = AgentContext()
    turn = pydantic_runtime._Turn(
        model=None, system_prompt="prefix", tools=[], skill_tools=[], middleware=[], state={"messages": []},
        context=context, reporter=None,
    )
    turn.attempt = pydantic_runtime._AttemptOptions(TurnMessage(role="system", content="prefix"), [], context)
    turn.failure_hints["lookup", "shared"] = "different error"
    key = "sk-" + "a" * 36
    structured = pai.StructuredContent({"secret": key})
    prompt = pai.UserPromptPart([structured])
    success = pai.ToolReturnPart("lookup", {"count": 3}, "shared")
    failed = pai.ToolReturnPart("lookup", "private error", "shared", outcome="failed")
    request = pai.ModelRequest(parts=[prompt, success, failed], conversation_id="conversation")
    suspended = pai.ModelResponse(parts=[pai.TextPart("in progress")], state="suspended")
    _, (sent, last), estimates = turn.bounded_input([request, suspended])
    assert last is suspended and "in progress" not in str(estimates)
    safe, data, failure = sent.parts
    assert sent.conversation_id == request.conversation_id
    assert type(safe.content[0]) is pai.TextContent and "[API key]" in safe.content[0].content
    assert key not in str(sent) and structured.value["secret"] == key
    assert data is success and data.content == {"count": 3}
    assert failure.outcome == "failed" and "private error" not in failure.content
    assert failed.content == "private error"
