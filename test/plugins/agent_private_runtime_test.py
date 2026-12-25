"""Exercise private Atlas limits with real Pydantic AI and an offline provider."""
# ruff: noqa: S101

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from hyperbot.atlas.inline import InlineChatStore
from pydantic_ai import ModelContextWindowExceededError
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.usage import RequestUsage

from test.integration.scripted_model import answer, pai
from utils.agent_protocol import ConversationRef
from utils.agents import cognitive, pydantic_runtime
from utils.agents.private_turn import PrivateChatRun, private_run
from utils.tool_registry import tool

pytestmark = pytest.mark.asyncio


@pytest.fixture
def private_task(monkeypatch):
    from plugins.agent.private_tasks import create_agent, identity

    async def run(*, steps, size=100, window=128000, overflow_at=None, ignore_stop=False, stall=False):
        reads, attempts, results, views = [], [], [], []
        access = identity("42", "123")

        @tool
        async def search_messages(index: int) -> str:
            """Look up a distinct test receipt."""
            reads.append(index)
            return f"receipt-{index}:" + "测" * size + ":end"

        async def respond(messages, info):
            parts = [part for message in messages for part in message.parts]
            receipts = [p.content for p in parts if isinstance(p, pai.ToolReturnPart)]
            views.append(receipts)
            length = 13000 + sum(len(str(value)) for value in receipts)
            names = {t.name for t in info.function_tools}
            names.update(t.kind for t in info.model_request_parameters.native_tools)
            attempts.append((names, length))
            if stall:
                await asyncio.Future()
            assert any(isinstance(p, pai.UserPromptPart) and "test-query" in str(p.content) for p in parts)
            if reads:
                assert f"receipt-{reads[-1]}:" in str(receipts[-1])
            if length > window or len(attempts) == overflow_at:
                raise ModelContextWindowExceededError("contract-model", "input too large")
            index = len(reads)
            if index < steps and (names or ignore_stop):
                response = answer(tool_calls=[{"name": "search_messages", "args": {"index": index}, "id": f"r{index}"}])
            else:
                response = answer("done")
            response.usage = RequestUsage(input_tokens=length, output_tokens=20)
            return response

        model = FunctionModel(respond, model_name="contract-model")
        monkeypatch.setattr(cognitive, "create_agent_model", lambda **_: model)
        monkeypatch.setattr(cognitive, "catalog_model_profile", lambda *_: {"max_input_tokens": window})
        monkeypatch.setattr(cognitive, "agent_tools", SimpleNamespace(
            direct_tools=[search_messages], skill_tools=[], restricted_tools=[],
        ))
        monkeypatch.setattr(cognitive, "detect_browser_capture_intent", AsyncMock(return_value=set()))
        monkeypatch.setattr(cognitive, "build_document_spec", lambda: None)
        engine = cognitive.ChatEngine()

        async def host(harness):
            scope = PrivateChatRun("123", harness=harness, session_key=harness.host.session(access).key)
            with private_run.set(scope):
                result = await engine.chat_agent(
                    [{"role": "user", "content": "test-query", "id": "qq:session:trigger:12"}],
                    user_id="123", user_name="test", conversation=ConversationRef("qq", "42", "private", "123"),
                    allow_native_web_search=False, include_messages=True,
                )
            results.append(result)
            if result["status"] == "success":
                return result["response"]["messages"][-1].text
            return None

        async with create_agent(
            InlineChatStore(access.owner), lambda *_: True, host, lambda *_: True, foreground=True,
        ) as agent:
            task = await agent.run_chat(access, "long", "test-query", context={"private_autopilot": True, "auto_plan": True})
        result, = results
        return SimpleNamespace(task=task, result=result, reads=reads, attempts=attempts, usage=result["usage"], views=views)

    return run


@pytest.mark.parametrize(("window", "size"), [(32000, 9500), (64000, 15000)])
async def test_long_private_turn_compacts_multiple_reads_before_overflow(private_task, window, size):
    run = await private_task(steps=8, window=window, size=size)
    assert run.task.status == "completed" and run.task.result == "done"
    assert run.reads == list(range(8))
    assert run.usage["model_calls"] == 9 and not run.usage["model_retries"]
    assert any(event.get("handler") == "tiered" for event in run.usage["harness_events"])


async def test_first_oversized_read_retries_with_a_marked_preview_and_keeps_original_receipt(private_task):
    run = await private_task(steps=1, window=16000, size=9500)
    assert run.task.status == "completed" and run.reads == [0]
    assert run.usage["model_retries"] == 1
    _, (full,), (preview,) = run.views
    assert preview.startswith(full[:1024]) and preview.endswith(full[-1024:])
    assert "[read truncated after context overflow]" in preview
    original = next(m for m in run.result["response"]["messages"] if m.role == "tool")
    assert original.text == full


async def test_private_overflow_retry_keeps_final_request_and_never_replays_reads(private_task, monkeypatch):
    monkeypatch.setattr(pydantic_runtime.EnvConfig, "AGENT_MODEL_CALL_LIMIT", 4)
    run = await private_task(steps=7, size=2000, overflow_at=3)
    assert run.task.status == "completed" and run.reads == [0, 1, 2]
    assert run.usage["model_requests"] == 4 and run.usage["model_retries"] == 1
    assert run.attempts[3][1] < run.attempts[2][1]
    assert run.attempts[-2][0] and not run.attempts[-1][0]


@pytest.mark.parametrize("ignore_stop", [False, True])
async def test_explicit_attempt_cap_blocks_even_unadvertised_last_tool(private_task, monkeypatch, ignore_stop):
    from utils.providers.web_search import WebSearch

    monkeypatch.setattr(cognitive, "provider_hosted_tools_middleware", lambda *args, **kwargs: WebSearch())
    monkeypatch.setattr(pydantic_runtime.EnvConfig, "AGENT_MODEL_ATTEMPT_LIMIT", 2)
    run = await private_task(steps=5, ignore_stop=ignore_stop)
    assert run.reads == [0] and len(run.attempts) == 2
    assert "web_search" in run.attempts[0][0] and not run.attempts[1][0]
    if ignore_stop:
        assert run.result["error_code"] == "budget_exceeded" and run.task.status == "blocked"
    else:
        assert run.task.status == "completed"


async def test_private_provider_deadline_expires_inside_job(private_task, monkeypatch):
    monkeypatch.setattr(pydantic_runtime.EnvConfig, "AGENT_MODEL_ATTEMPT_LIMIT", 3)
    monkeypatch.setattr(pydantic_runtime.EnvConfig, "AGENT_LLM_TIMEOUT_SECONDS", 0.05)
    async with asyncio.timeout(15):
        run = await private_task(steps=1, stall=True)
    assert run.result["error_code"] == "ModelTimeoutError" and run.result["status"] == "timeout"
    assert not run.reads and 1 <= len(run.attempts) <= 3
