# ruff: noqa: S101


from core.runtime.subagents import document
from core.runtime.tool_errors import read_only_error_message
from test.configuration import overrides


def test_search_rate_limit_stops_retrying():
    message = read_only_error_message(RuntimeError("429 Too Many Requests"))

    assert "停止继续搜索" in message
    assert "可能不完整" in message


def test_search_quota_error_stops_switching_backends():
    message = read_only_error_message(RuntimeError("Tavily usage limit exceeded"))

    assert "停止继续搜索" in message


def test_build_document_spec_configures_media_policy(monkeypatch):
    captured = {}

    def fake_create_agent_model(**kwargs):
        captured["model_kwargs"] = kwargs
        return "basic-llm"

    monkeypatch.setattr(document, "create_agent_model", fake_create_agent_model)

    subagent = document.build_document_spec()

    assert captured["model_kwargs"]["model"] == overrides().BASIC_MODEL
    assert subagent["name"] == "document-agent"
    assert subagent["model"] == "basic-llm"
    [policy] = subagent["middleware"]
    assert policy.model == overrides().BASIC_MODEL
    assert policy.role == "basic"
    assert policy.max_images == overrides().MAX_INLINE_IMAGES
    assert policy.max_bytes == overrides().MAX_INLINE_MEDIA_BYTES
