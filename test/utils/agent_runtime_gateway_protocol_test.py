# ruff: noqa: S101

"""Verify the runtime gateway bridges neutral identity into the Harness."""

from __future__ import annotations

import pytest

from core.contracts import AgentArtifact, ConversationRef, Participant
from core.contracts.runtime import AgentRuntimeRequest
from core.contracts.transcript import TurnMessage
from core.runtime.runtime_gateway import HyperBotRuntime


@pytest.mark.asyncio
async def test_runtime_maps_neutral_feishu_identity_without_group_semantics():
    captured: dict[str, object] = {}

    class Cognitive:
        async def chat_agent(self, messages, **kwargs):
            captured["messages"] = messages
            captured.update(kwargs)
            return {
                "response": {"messages": []},
                "artifacts": [],
                "should_reply": False,
            }

    conversation = ConversationRef(
        platform="feishu",
        account_id="app-1",
        tenant_id="tenant-1",
        kind="thread",
        conversation_id="chat-1",
    )
    principal = Participant(id="user-1", display_name="Alice", role="member")

    await HyperBotRuntime(Cognitive()).prompt(
        AgentRuntimeRequest(
            prompt="hello",
            conversation=conversation,
            principal=principal,
            capabilities=frozenset({"common.weather"}),
            workspace_key="feishu:tenant-1:thread:chat-1",
        )
    )

    assert captured["user_id"] == "user-1"
    assert captured["user_name"] == "Alice"
    assert captured["group_id"] is None
    assert captured["group_member_role"] == "member"
    assert captured["conversation"] is conversation
    assert captured["principal"] is principal
    assert captured["capabilities"] == frozenset({"common.weather"})
    assert captured["workspace_key_override"] == "feishu:tenant-1:thread:chat-1"


@pytest.mark.asyncio
async def test_runtime_derives_legacy_qq_group_id_from_neutral_conversation():
    captured: dict[str, object] = {}

    class Cognitive:
        async def chat_agent(self, _messages, **kwargs):
            captured.update(kwargs)
            return {"response": {"messages": []}, "artifacts": [], "should_reply": False}

    await HyperBotRuntime(Cognitive()).prompt(
        AgentRuntimeRequest(
            prompt="hello",
            conversation=ConversationRef(
                platform="qq",
                account_id="bot-1",
                kind="group",
                conversation_id="123",
            ),
            principal=Participant(id="456", display_name="Bob", role="member"),
        )
    )

    assert captured["user_id"] == "456"
    assert captured["group_id"] == 123
    assert captured["group_member_role"] == "member"


@pytest.mark.asyncio
async def test_runtime_derives_platform_scoped_workspace_when_key_is_omitted():
    captured: dict[str, object] = {}

    class Cognitive:
        async def chat_agent(self, _messages, **kwargs):
            captured.update(kwargs)
            return {"response": {"messages": []}, "artifacts": [], "should_reply": False}

    conversation = ConversationRef(
        platform="feishu",
        account_id="app-1",
        tenant_id="tenant-1",
        kind="thread",
        conversation_id="chat/1",
    )
    await HyperBotRuntime(Cognitive()).prompt(
        AgentRuntimeRequest(
            prompt="hello",
            conversation=conversation,
            principal=Participant(id="user-1", display_name="Alice"),
        )
    )

    workspace_key = captured["workspace_key_override"]
    assert isinstance(workspace_key, str)
    assert workspace_key.startswith("workspace-h-")
    assert "/" not in workspace_key


@pytest.mark.asyncio
async def test_runtime_forwards_platform_tool_overrides():
    captured: dict[str, object] = {}

    class Cognitive:
        async def chat_agent(self, _messages, **kwargs):
            captured.update(kwargs)
            return {"response": {"messages": []}, "artifacts": [], "should_reply": False}

    tool = object()
    await HyperBotRuntime(Cognitive()).prompt(
        AgentRuntimeRequest(prompt="hello", tool_overrides=(tool,))
    )

    assert captured["tool_overrides"] == (tool,)


@pytest.mark.asyncio
async def test_runtime_prompt_returns_neutral_artifacts_without_platform_conversion():
    class Cognitive:
        async def chat_agent(self, _messages, **kwargs):
            return {
                "response": {"messages": [{"content": "done"}]},
                "artifacts": [
                    AgentArtifact(
                        kind="image",
                        data=b"image",
                        mime_type="image/png",
                    )
                ],
                "should_reply": True,
            }

    result = await HyperBotRuntime(Cognitive()).prompt(
        AgentRuntimeRequest(prompt="hello")
    )

    assert result.text == "done"
    assert result.artifacts[0].kind == "image"
    assert result.artifacts[0].data == b"image"


@pytest.mark.asyncio
async def test_runtime_prompt_drops_responses_reasoning_blocks():
    class Cognitive:
        async def chat_agent(self, _messages, **kwargs):
            del kwargs
            return {
                "response": {
                    "messages": [
                        TurnMessage(role="assistant",
                            content=[
                                {
                                    "type": "reasoning",
                                    "content": [
                                        {"type": "reasoning_text", "text": "private chain"}
                                    ],
                                },
                                {"type": "text", "text": "visible answer"},
                            ]
                        )
                    ]
                },
                "should_reply": True,
            }

    result = await HyperBotRuntime(Cognitive()).prompt(
        AgentRuntimeRequest(prompt="hello")
    )

    assert result.text == "visible answer"


@pytest.mark.asyncio
async def test_job_evidence_is_opt_in_and_does_not_use_chat_decisions(monkeypatch):
    from pydantic import BaseModel

    class Draft(BaseModel):
        title: str

    draft = Draft(title="Summary")
    final = TurnMessage(role="assistant", content="done", finish_reason="stop")
    messages = [TurnMessage(role="tool", content="evidence"), final]

    class Cognitive:
        async def chat_agent(self, *_args, **kwargs):
            return {
                "response": {"messages": messages, "structured_response": draft},
                "uni_messages": [AgentArtifact("image", b"unauthorized", "image/png")],
                "should_reply": False,
            }

    async def unexpected_decision(*_args):
        pytest.fail("Job output should not invoke citation selection")

    monkeypatch.setattr("core.runtime.runtime_gateway._message_output", unexpected_decision)
    runtime = HyperBotRuntime(Cognitive())
    plain = await runtime.prompt(AgentRuntimeRequest(job_prompt="scheduled-task"))
    assert plain.status == "silent" and not plain.messages and not plain.artifacts
    assert plain.structured_output is None
    from core.providers.deepseek import news as research

    monkeypatch.setattr(research, "model_supports_native_web_search", lambda *_: False)
    job = AgentRuntimeRequest(job_prompt="daily-news", output_schema=Draft, include_messages=True)
    with pytest.raises(RuntimeError, match="official DeepSeek"):
        await runtime.prompt(job)
    monkeypatch.setattr(research, "model_supports_native_web_search", lambda *_: True)
    monkeypatch.setattr(research, "native_web_search_tools", lambda *_: ("deepseek_read_url",))
    news = await runtime.prompt(job)
    assert news.messages == tuple(messages) and news.finish_reason == "stop"
    assert news.structured_output == draft and news.text == "done"


@pytest.mark.asyncio
async def test_malformed_engine_response_fails_closed():
    class Cognitive:
        async def chat_agent(self, *_args, **kwargs):
            return {"artifacts": [AgentArtifact("image", b"unverified", "image/png")]}

    result = await HyperBotRuntime(Cognitive()).prompt(AgentRuntimeRequest())
    assert result.status == "failed" and result.error_code == "invalid_agent_result"
    assert not result.artifacts
