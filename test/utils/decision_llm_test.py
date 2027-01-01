# ruff: noqa: S101


import pytest
from pydantic import BaseModel, Field

from core.decision import decision_llm
from core.providers import llm_factory
from test.configuration import overrides


class Gateway(BaseModel):
    is_safe: bool = Field(default=False)

def capture_call(monkeypatch, *, safe=True):
    captured = {}

    async def run(params, instructions, prompt, **kwargs):
        captured.update(kwargs, llm_kwargs=params, instructions=instructions, prompt=prompt)
        return Gateway(is_safe=safe)

    monkeypatch.setattr("core.runtime.pydantic_auxiliary.run_auxiliary", run)
    return captured


@pytest.mark.asyncio
async def test_decision_explicit_function_calling_keeps_request_shape_for_deepseek(monkeypatch):
    captured = capture_call(monkeypatch)
    monkeypatch.setattr(overrides(), "DECISION_MODEL", "deepseek-v4-flash")
    monkeypatch.setattr(overrides(), "DECISION_MODEL_PROVIDER", "deepseek")
    monkeypatch.setattr(overrides(), "LLM_PROVIDERS", {
        "deepseek": {"type": "deepseek", "api_mode": "chat_completions"},
    })

    response = await decision_llm.decision_structured(
        system_prompt="Classify the gateway.",
        user_prompt="Is this gateway safe?",
        schema=Gateway,
        temperature=0,
        extra_body={"thinking": {"type": "disabled"}},
        method="function_calling",
    )

    assert response.is_safe is True
    assert captured["schema"] is Gateway
    assert captured["method"] == "function_calling"
    assert captured["llm_kwargs"] == {
        "model": "deepseek-v4-flash",
        "streaming": False,
        "max_retries": 2,
        "timeout": 30,
        "provider": "deepseek",
        "temperature": 0,
        "extra_body": {"thinking": {"type": "disabled"}},
        "tags": ["hyperbot:decision"],
    }
    assert "Classify the gateway." in captured["instructions"]
    assert captured["prompt"] == "Is this gateway safe?"


@pytest.mark.parametrize("content", ['```json\n{"is_safe": true}\n```', '判断如下：{"is_safe": true}'])
@pytest.mark.asyncio
async def test_deepseek_route_without_model_card_keeps_schema_in_prompt(monkeypatch, content):
    from pydantic_ai.models.function import FunctionModel

    from test.integration.scripted_model import answer

    calls = []
    async def classify(messages, info):
        calls.append(info.instructions)
        assert messages[-1].parts[-1].content == "你好"
        assert not info.output_tools
        return answer(content)

    monkeypatch.setattr("core.runtime.pydantic_auxiliary.create_agent_model", lambda **kw: FunctionModel(classify))
    monkeypatch.setattr(overrides(), "LLM_PROVIDERS", {
        "deepseek": {"type": "deepseek", "api_mode": "chat_completions"},
    })

    response = await decision_llm.DecisionLLM(model="deepseek-flash", provider="deepseek").structured(
        "判断是否安全", "你好", Gateway
    )

    assert response.is_safe is True
    assert len(calls) == 1
    assert "Return only valid JSON" in calls[0] and '"is_safe"' in calls[0]


@pytest.mark.asyncio
async def test_decision_llm_class_allows_explicit_model_override(monkeypatch):
    captured = capture_call(monkeypatch, safe=False)

    llm = decision_llm.DecisionLLM(model="custom-route", provider="deepseek")
    response = await llm.structured("", "使用json格式回答: Is this gateway safe?", Gateway, method="json_mode")

    assert response.is_safe is False
    assert captured["llm_kwargs"]["model"] == "custom-route"
    assert captured["llm_kwargs"]["provider"] == "deepseek"
    assert captured["method"] == "json_mode"


@pytest.mark.asyncio
async def test_decision_llm_uses_decision_model_and_tag(monkeypatch):
    captured = capture_call(monkeypatch)
    monkeypatch.setattr(overrides(), "DECISION_MODEL", "decision-model")
    monkeypatch.setattr(overrides(), "DECISION_MODEL_PROVIDER", "decision-provider")
    monkeypatch.setattr(overrides(), "LLM_PROVIDERS", {
        "decision-provider": {"type": "openai", "api_mode": "chat_completions"},
    })

    response = await decision_llm.decision_structured("判断", "你好", Gateway)

    assert response.is_safe is True
    assert captured["llm_kwargs"]["model"] == "decision-model"
    assert captured["llm_kwargs"]["provider"] == "decision-provider"
    assert captured["llm_kwargs"]["tags"] == ["hyperbot:decision"]


@pytest.mark.asyncio
async def test_provider_decision_extra_body_merges_with_call_site_override(monkeypatch):
    captured = capture_call(monkeypatch)
    monkeypatch.setattr(overrides(), "LLM_PROVIDERS", {
        "deepseek": {
            "type": "deepseek",
            "api_mode": "chat_completions",
            "decision_extra_body": {"thinking": {"type": "disabled"}, "top_p": 0.5},
        },
    })

    llm = decision_llm.DecisionLLM(model="deepseek-v4-flash", provider="deepseek")
    await llm.structured("判断", "你好", Gateway, method="json_mode")
    assert captured["llm_kwargs"]["extra_body"] == {"thinking": {"type": "disabled"}, "top_p": 0.5}

    await llm.structured("判断", "你好", Gateway, method="json_mode", extra_body={"thinking": {"type": "enabled"}})
    assert captured["llm_kwargs"]["extra_body"] == {"thinking": {"type": "enabled"}, "top_p": 0.5}


@pytest.mark.parametrize("profile,capabilities,expected", [
    ({"type": "openai", "api_mode": "responses"}, {"structured_output": True}, {"method": "json_schema", "strict": True}),
    ({"type": "openai", "api_mode": "chat_completions", "base_url": "https://proxy.example/v1"},
     {"structured_output": True, "tool_calling": True}, {"method": "function_calling"}),
    ({"type": "openai", "api_mode": "chat_completions", "base_url": "https://proxy.example/v1"},
     {}, {"method": "json_mode"}),
    ({"type": "google", "api_mode": "generate_content"}, {}, {"method": "json_schema"}),
    ({"type": "anthropic", "api_mode": "messages"}, {"structured_output": True}, {"method": "json_schema"}),
    ({"type": "anthropic", "api_mode": "messages"}, {}, {"method": "function_calling"}),
    ({"type": "deepseek", "api_mode": "chat_completions"}, {"structured_output": True}, {"method": "text_json"}),
    ({"type": "deepseek", "api_mode": "chat_completions"},
     {"reasoning_output": True, "tool_calling": True, "structured_output": True}, {"method": "text_json"}),
    ({"type": "deepseek", "api_mode": "chat_completions"}, {}, {"method": "text_json"}),
    ({"type": "openai", "api_mode": "chat_completions", "base_url": "https://proxy.example/v1"},
     {"reasoning_output": True, "tool_calling": True}, {"method": "function_calling"}),
    ({"type": "openai", "api_mode": "responses", "structured_output_method": "json_mode"},
     {"structured_output": True}, {"method": "json_mode"}),
])
def test_structured_strategy_respects_adapter_and_endpoint(monkeypatch, profile, capabilities, expected):
    monkeypatch.setattr(overrides(), "LLM_PROVIDERS", {"configured": profile})
    monkeypatch.setattr(llm_factory, "catalog_model_profile", lambda *args: capabilities)
    options = llm_factory.structured_output_options("model", "configured")
    assert options == expected


def test_official_deepseek_responses_route_uses_prompt_schema(monkeypatch):
    monkeypatch.setattr(overrides(), "LLM_PROVIDERS", {
        "deepseek_responses": {
            "type": "openai",
            "api_mode": "responses",
            "base_url": "https://api.deepseek.com",
        },
    })
    options = llm_factory.structured_output_options(
        "deepseek-flash", "deepseek_responses"
    )
    assert options == {"method": "text_json"}


def test_explicit_method_overrides_thinking_mode_default(monkeypatch):
    monkeypatch.setattr(overrides(), "LLM_PROVIDERS", {
        "configured": {"type": "deepseek", "api_mode": "chat_completions"},
    })
    options = llm_factory.structured_output_options(
        "deepseek-v4-flash", "configured", method="function_calling"
    )
    assert options == {"method": "function_calling"}


@pytest.mark.asyncio
async def test_json_schema_uses_strict_and_validates_result_without_second_request(monkeypatch):
    from pydantic_ai import exceptions
    from pydantic_ai.models.function import FunctionModel

    from test.integration.scripted_model import answer

    calls = []

    async def invalid(messages, info):
        calls.append(info)
        return answer('{"is_safe": "invalid"}')

    monkeypatch.setattr("core.runtime.pydantic_auxiliary.create_agent_model", lambda **kwargs: FunctionModel(invalid))
    with pytest.raises(exceptions.UnexpectedModelBehavior):
        await decision_llm.DecisionLLM(model="gpt-5.4", provider="openai").structured(
            "判断", "输入", Gateway, method="json_schema",
        )
    assert len(calls) == 1
    assert calls[0].model_request_parameters.output_object.strict is True
