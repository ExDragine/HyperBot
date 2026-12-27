"""Run actual Pydantic AI capabilities against local function models."""

# ruff: noqa: S101
import asyncio

import pytest
from pydantic_ai import Tool
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.exceptions import ModelRequestTimeout, ModelServerError, RetryModelRequest
from pydantic_ai.models.function import FunctionModel
from pydantic_ai_harness.wrap_up_at_limits import DEFAULT_WRAP_UP_PROMPT

from test.integration.scripted_model import OfflineModel, answer, exercise, scripted_model
from utils.agents import pydantic_auxiliary, pydantic_runtime
from utils.agents.execution import failure_code
from utils.agents.private_turn import PrivateChatRun
from utils.agents.qq_turn import bind_turn
from utils.agents.usage import collect_run_usage
from utils.providers.web_search import WebSearch

pytestmark = pytest.mark.asyncio


class Redirect(AbstractCapability):
    """Select a serving model before the original model sees a request."""

    def __init__(self, target):
        self.target = target

    async def prepare_model_request(self, ctx, request_context):
        if request_context.model is not self.target:
            raise RetryModelRequest(model=self.target)
        return request_context


@pytest.mark.parametrize("component", ["main", "assistant"])
async def test_model_redirect_uses_the_serving_model_once(monkeypatch, component):
    async def respond(messages, info):
        return answer("from redirect")

    target = FunctionModel(respond, model_name="serving-model")
    original = scripted_model([])
    with collect_run_usage() as usage:
        if component == "main":
            monkeypatch.setattr(pydantic_runtime, "execution_controls", lambda *a, **kw: [Redirect(target)])
            result = await exercise(original, [], prompt="question")
            assert result["messages"][-1].text == "from redirect"
        else:
            monkeypatch.setattr(pydantic_auxiliary, "create_agent_model", lambda **kw: original)
            result = await pydantic_auxiliary.run_auxiliary({}, "system", "question", capabilities=[Redirect(target)])
            assert result == "from redirect"
    counts = usage.snapshot()
    assert counts["model_calls"] == counts["model_requests"] == 1
    assert counts["model_retries"] == 0
    assert [(row["component"], row["model"]) for row in counts["models"]] == [(component, "serving-model")]


@pytest.mark.parametrize(("logical", "physical"), [(1, 4), (4, 1), (1, 1)])
async def test_one_wrap_up_prompt_without_local_or_hosted_tools(monkeypatch, logical, physical):
    seen = []
    monkeypatch.setattr(pydantic_runtime.EnvConfig, "AGENT_MODEL_CALL_LIMIT", logical)
    monkeypatch.setattr(pydantic_runtime.EnvConfig, "AGENT_MODEL_ATTEMPT_LIMIT", physical)
    model = scripted_model([answer("done")], observe=lambda names, parts: seen.append((names, parts)))
    with collect_run_usage() as usage:
        await exercise(model, [], policies=[WebSearch()])
    (names, parts), = seen
    assert not names and DEFAULT_WRAP_UP_PROMPT not in str(parts)
    assert str(parts).count("这是最后一次回答机会") == 1
    events = [e["reason"] for e in usage.snapshot()["harness_events"] if e["kind"] == "wrap_up"]
    assert events == (["request_limit"] if logical == 1 else [])


async def test_private_request_timeout_cancels_the_model_once(monkeypatch):
    attempts = []

    async def blocked(messages, info):
        attempts.append("started")
        try:
            await asyncio.sleep(2)
        finally:
            attempts.append("closed")
        return answer("late")

    monkeypatch.setattr(pydantic_runtime.EnvConfig, "AGENT_LLM_TIMEOUT_SECONDS", 0.08)
    with bind_turn(PrivateChatRun("test")), collect_run_usage() as usage, pytest.raises(ModelRequestTimeout) as exc:
        await exercise(FunctionModel(blocked), [])
    assert failure_code(exc.value) == "ModelTimeoutError"
    assert attempts == ["started", "closed"]
    assert usage.snapshot()["model_calls"] == usage.snapshot()["model_errors"] == 1


async def test_private_retry_uses_the_remaining_model_deadline(monkeypatch):
    timeouts = []

    async def respond(messages, info):
        timeouts.append(info.model_settings["request_timeout"])
        if len(timeouts) == 1:
            raise ModelServerError("test", "transient", retry_after=0.02)
        return answer("done")

    monkeypatch.setattr(pydantic_runtime.EnvConfig, "AGENT_LLM_TIMEOUT_SECONDS", 30)
    model = OfflineModel(respond, settings={"request_timeout": 10})
    with bind_turn(PrivateChatRun("test")):
        await exercise(model, [])
    first, retry = timeouts
    assert first == 10
    assert 0 < retry < first


async def test_receipt_is_published_once_when_a_model_attempt_retries(monkeypatch):
    executed = []
    attempts = []
    prepared = []

    async def lookup() -> str:
        executed.append("called")
        return "result"

    class RetryOnce(AbstractCapability):
        async def prepare_model_request(self, ctx, request_context):
            prepared.append((ctx.run_step, request_context.attempt))
            if ctx.run_step == 2 and request_context.attempt == 1:
                raise RetryModelRequest()
            return request_context

    monkeypatch.setattr(pydantic_runtime, "execution_controls", lambda *a, **kw: [RetryOnce()])
    model = scripted_model([
        answer(tool_calls=[{"name": "lookup", "args": {}, "id": "unique"}]), answer("done"),
    ], observe=lambda names, parts: attempts.append(parts))
    result = await exercise(model, [Tool(lookup)])
    assert prepared == [(1, 1), (2, 1), (2, 2)]
    assert executed == ["called"] and len(attempts) == 2
    assert [m.tool_call_id for m in result["messages"] if m.role == "tool"] == ["unique"]


async def test_last_physical_attempt_after_transient_error_has_no_tools(monkeypatch):
    seen = []
    monkeypatch.setattr(pydantic_runtime.EnvConfig, "AGENT_MODEL_CALL_LIMIT", 5)
    monkeypatch.setattr(pydantic_runtime.EnvConfig, "AGENT_MODEL_ATTEMPT_LIMIT", 2)

    def transient(messages, info):
        raise ModelServerError("contract-model", "transient", retry_after=0)

    model = scripted_model([transient, answer("done")], observe=lambda names, parts: seen.append((names, parts)))
    with collect_run_usage() as usage:
        await exercise(model, [], policies=[WebSearch()])
    first, last = seen
    assert "web_search" in first[0] and not last[0]
    assert "这是最后一次回答机会" not in str(first[1])
    assert str(last[1]).count("这是最后一次回答机会") == 1
    counts = usage.snapshot()
    assert counts["model_calls"] == 2 and counts["model_retries"] == counts["model_errors"] == 1


async def test_streamed_auxiliary_calls_are_metered(monkeypatch):
    from pydantic_ai import messages as pai
    from pydantic_ai.capabilities import on_event

    streamed = []

    class Observe(AbstractCapability):
        @on_event(pai.PartStartEvent)
        async def observe(self, ctx, event):
            streamed.append(event.part)

    async def stream(messages, info):
        yield "o"
        yield "k"

    model = FunctionModel(stream_function=stream, model_name="streaming-model")
    monkeypatch.setattr(pydantic_auxiliary, "create_agent_model", lambda **kw: model)
    with collect_run_usage() as usage:
        result = await pydantic_auxiliary.run_auxiliary({}, "system", "question", capabilities=[Observe()])
    assert result == "ok" and streamed
    assert usage.snapshot()["model_calls"] == usage.snapshot()["usage_reported_calls"] == 1
