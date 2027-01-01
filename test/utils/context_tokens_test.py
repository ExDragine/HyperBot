"""Tests for QQ's model-facing projection, estimates and usage boundaries."""

# ruff: noqa: S101
import json

import pytest
from pydantic_ai.usage import RequestUsage

from core.contracts.transcript import TurnMessage
from core.runtime.context_tokens import context_breakdown, message_tokens, native_inputs, text_tokens, tool_tokens
from core.runtime.session_context import SessionWindow, compact_history, qq_history, split_history
from core.runtime.usage import RunUsage, UsageRegistry


def test_fallback_counts_chinese_and_full_tool_declarations():
    assert text_tokens("中" * 300) == 300
    assert text_tokens("a" * 300) == 100
    assert text_tokens("abc你好") == 3
    schema = {"name": "lookup", "parameters": {"type": "object"}}
    assert tool_tokens([{**schema, "description": "测试" * 100}]) > tool_tokens([schema]) + 180
    assert message_tokens({"content": [{"type": "image_url", "image_url": {"url": "a" * 50000}}]}) < 500


def test_native_estimates_count_thinking_and_retry_feedback_without_retaining_payloads():
    from pydantic_ai import messages as pai

    messages = [
        pai.ModelResponse(parts=[pai.ThinkingPart("分析" * 20, signature="sig" * 1000), pai.TextPart("回复")]),
        pai.ModelRequest(parts=[pai.RetryFeedbackPart("请修正", retry=pai.RetryInfo("model_retry"))]),
    ]
    usage = RunUsage()
    usage.start_model(1, "assistant", "unknown", native_inputs(messages), [])
    usage.finish_model(1, None, failed=False)
    snapshot = usage.snapshot()
    estimate = snapshot["calls"][0]["estimated"]
    assert estimate["assistant"] == message_tokens({"content": ["分析" * 20, "回复"]})
    assert estimate["current"] == message_tokens({"content": "请修正"})
    assert all(text not in str(snapshot) for text in ("分析", "回复", "请修正", "sig"))


def test_personal_projection_preserves_structured_and_delayed_context():
    data = {
        "own_messages": [], "turn_status": "settled", "reply_receipt": {"reply_row_id": 42},
        "trigger": {"time_ms": 1000, "message_id": "5", "content": "问题", "attachments": []},
    }
    original = {"id": "qq:session:turn:1:input", "role": "user", "content": json.dumps(data)}
    shared = {**original, "id": "qq:group:turn:1"}
    compact, same = compact_history([original, shared], {"content": "hi"})
    assert compact["content"] == "[1000 #5] 问题"
    assert compact["id"] == original["id"] and same == shared
    assert json.loads(original["content"]) == data
    late = json.dumps({"session": {"replies_delivered_after_trigger": [{"reply_row_id": 42}]}})
    for current in (late + "\n正文", [{"type": "text", "text": late}]):
        assert json.loads(compact_history([original], {"content": current})[0]["content"]) == data
    for change in [{"quote": {"content": "引用"}}, {"attachments": [{"path": "file"}]}]:
        item = {**data, "trigger": {**data["trigger"], **change}}
        message = {**original, "content": json.dumps(item)}
        assert json.loads(compact_history([message], {})[0]["content"]) == item


def test_history_limits_keep_complete_pairs_and_honor_overrides():
    assert SessionWindow(32000, .25, 128000).available() == 32000
    assert SessionWindow(32000, .25, 4096).available(reserved_tokens=4097) == 0
    assert SessionWindow(32000, .25).available() == 8000
    pair = [{"role": "user", "content": "问" * 20}, {"role": "assistant", "content": "答" * 20}]
    def fits(messages, limit):
        return SessionWindow(limit).select(
            messages, starts_turn=lambda item: item["role"] == "user", tokens=message_tokens,
        )

    assert fits(pair * 3, 50) == pair
    assert not fits(pair, 40)


def test_quoted_group_exchange_survives_qq_history_trimming():
    from types import SimpleNamespace

    quoted = json.dumps({"source": "qq_group_exchange", "selection": "quote"})
    messages = [
        TurnMessage(role="user", content=quoted, id="qq:group:turn:8"),
        TurnMessage(role="user", content=quoted, id="qq:session:turn:9:input"),
    ]
    context = SimpleNamespace(conversation=None, user_id="7", group_id=3)
    window = SessionWindow(message_tokens(messages[0], "unknown"))
    view = qq_history(messages, context, window, "unknown")
    parts, _ = split_history(view.conversation.messages)
    assert [part.source_id for part in parts] == ["qq:group:turn:8"]


def test_skill_estimates_follow_native_prompt_roles_and_scoped_call_ids():
    instructions = TurnMessage(role="system", content="技能说明", context_source="skill")
    read = TurnMessage(role="tool", tool_call_id="1", content="技能内容")
    result = TurnMessage(role="tool", tool_call_id="1", content="查询结果")
    messages = [
        instructions,
        {"role": "assistant", "tool_calls": [{"name": "read_file", "args": {"path": "skills/x/SKILL.md"}, "id": "1"}]},
        read,
        {"role": "assistant", "tool_calls": [{"name": "lookup", "id": "1"}]},
        result,
    ]
    counts = context_breakdown(messages, [], "unknown")
    assert counts["skills"] == message_tokens(instructions, "unknown") + message_tokens(read, "unknown")
    assert counts["tool_results"] == message_tokens(result, "unknown")
    assert counts["system"] == 0


def test_callback_accounts_per_call_without_retaining_contents_or_counting_cache_twice():
    cb = RunUsage()
    messages = [
        {"role": "system", "content": "系统"}, {"role": "user", "content": "绝密", "id": "qq:session:turn:2:input"},
        {"role": "user", "content": "当前问题"},
        {"role": "assistant", "content": "", "tool_calls": [{"name": "read_file", "args": {"file_path": "/skills/x"}, "id": "s"}]},
        {"role": "tool", "tool_call_id": "s", "content": "说明"},
        {"role": "tool", "tool_call_id": "t", "content": "查到数据"},
    ]
    params = {"tools": [{"name": "lookup", "description": "工具"}]}
    cb.start_model(1, "main", "unknown", messages, params["tools"])
    cb.start_model(2, "main", "unknown", [], [])
    cb.finish_model(2, None, failed=True)
    metadata = RequestUsage(input_tokens=20, cache_read_tokens=12)
    cb.finish_model(1, metadata, failed=False)
    usage = cb.snapshot()
    first, second = usage["calls"]
    assert all(first["estimated"].values())
    assert first["estimated"] == context_breakdown(messages, params["tools"], "unknown")
    assert usage["input_tokens"] == first["input_tokens"] == 20
    assert first["cache_read_tokens"] == 12 and second["input_tokens"] is None
    assert "绝密" not in str(usage)
    registry = UsageRegistry()
    registry.record(run_id="x", status="success", error_code=None, duration=1, usage=usage)
    overview = registry.snapshot(include_recent=False)
    assert overview["last_calls"] == usage["calls"] and "recent_runs" not in overview


def test_optional_local_tokenizer_is_used_without_network(tmp_path, monkeypatch):
    tokenizers = pytest.importorskip("tokenizers")
    from core.runtime.context_tokens import _encoder
    from test.configuration import overrides

    tokenizer = tokenizers.Tokenizer(tokenizers.models.WordLevel({"测试分词": 0}))
    tokenizer.pre_tokenizer = tokenizers.pre_tokenizers.Whitespace()
    tokenizer.truncation = tokenizers.Truncation(max_length=1)
    tokenizer.padding = tokenizers.Padding(length=8)
    path = tmp_path / "tokenizer.json"
    tokenizer.save(str(path))
    monkeypatch.setattr(overrides(), "ADVAN_MODEL", "offline-test")
    monkeypatch.setenv("HYPERBOT_TOKENIZER_JSON", str(path))
    _encoder.cache_clear()
    try:
        assert text_tokens("测试分词", "offline-test") == 1
        assert text_tokens("测试分词 测试分词", "offline-test") == 2
        assert text_tokens("测试分词", "other") == 4
    finally:
        _encoder.cache_clear()


def test_usage_calibration_only_reserves_more_within_current_main_model_turn():
    from core.runtime.usage import collect_run_usage, current_input_margin

    with collect_run_usage() as cb:
        cb.start_model(1, "main", "demo", [{"role": "user", "content": "问"}], [])
        cb.finish_model(1, RequestUsage(input_tokens=50), failed=False)
        assert current_input_margin("demo") == 1.5
        assert current_input_margin("other") == 1
    assert current_input_margin("demo") == 1


def test_qq_budget_removes_only_the_rejected_prefix_in_a_merged_request():
    from types import SimpleNamespace

    from pydantic_ai import messages as pai

    context = SimpleNamespace(conversation=None, user_id="7", group_id=None)
    prior = [TurnMessage(role="user", content="same", id=f"qq:session:turn:{i}") for i in range(2)]
    history = qq_history(prior, context, SessionWindow(), "unknown")
    parts, _ = split_history(history.conversation.messages)
    current = pai.UserPromptPart("same")
    request = pai.ModelRequest(parts=[*parts, current], metadata={"run": "test"})
    history.window = SessionWindow(message_tokens(prior[0]))
    (kept,), estimates = history.prepare([request], parts, [current], [])
    assert len(kept.parts) == 2 and kept.parts[0] is parts[1] and kept.parts[1] is current
    assert kept.metadata == request.metadata and len(request.parts) == 3
    assert [entry["id"] for entry in estimates] == ["qq:session:turn:1"]
