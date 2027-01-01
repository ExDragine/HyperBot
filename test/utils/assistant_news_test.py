# ruff: noqa: S101

import types

import pytest

from core.contracts.agent_context import AgentContext
from core.runtime import assistant as assistant_mod


@pytest.mark.asyncio
async def test_assistant_agent_respects_explicit_route_and_preserves_tool_results(monkeypatch):
    captured = {}
    result = {"messages": [types.SimpleNamespace(role="tool", content="evidence")]}
    invocation = AgentContext(workspace_dir='/news')

    async def run(params, instructions, content, *, context, return_result, **kwargs):
        captured.update(params)
        assert content == "research" and context == invocation and return_result
        return result

    monkeypatch.setattr("core.runtime.pydantic_auxiliary.run_auxiliary", run)
    returned = await assistant_mod.assistant_agent(
        user_prompt="research", use_model="news-model", model_role="daily_news",
        model_provider="news-provider", model_timeout=45,
        model_extra_body={"thinking": {"type": "disabled"}},
        context=invocation, return_result=True,
    )

    assert returned is result
    assert captured["provider"] == "news-provider"
    assert captured["timeout"] == 45
    assert captured["extra_body"] == {"thinking": {"type": "disabled"}}


