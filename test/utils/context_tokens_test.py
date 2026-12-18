"""Tests for QQ's model-facing projection, estimates and usage boundaries."""

# ruff: noqa: S101
import json
from types import SimpleNamespace

import pytest

from utils.agents.context_tokens import context_breakdown, message_tokens, text_tokens, tool_tokens
from utils.agents.legacy_usage import RunUsageCallback
from utils.agents.session_context import compact_history, history_budget, recent_complete_turns
from utils.agents.usage import UsageRegistry


def test_fallback_counts_chinese_and_full_tool_declarations():
    assert text_tokens("中" * 300) == 300
    assert text_tokens("a" * 300) == 100
    assert text_tokens("abc你好") == 3
    schema = {"name": "lookup", "parameters": {"type": "object"}}
    assert tool_tokens([{**schema, "description": "测试" * 100}]) > tool_tokens([schema]) + 180
    assert message_tokens({"content": [{"type": "image_url", "image_url": {"url": "a" * 50000}}]}) < 500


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
    cfg = SimpleNamespace(history_max_tokens=32000, history_window_fraction=.25)
    assert history_budget(cfg, {"max_input_tokens": 128000}) == 32000
    assert history_budget(cfg, {"max_input_tokens": 4096}, reserved_tokens=4097) == 0
    assert history_budget(cfg, {}) == 8000
    pair = [{"role": "user", "content": "问" * 20}, {"role": "assistant", "content": "答" * 20}]
    assert recent_complete_turns(pair * 3, 50) == pair
    assert not recent_complete_turns(pair, 40)


def test_callback_accounts_per_call_without_retaining_contents_or_counting_cache_twice():
    cb = RunUsageCallback()
    messages = [
        {"type": "system", "content": "系统"}, {"type": "human", "content": "绝密", "id": "qq:session:turn:2:input"},
        {"type": "human", "content": "当前问题"},
        {"type": "ai", "content": "", "tool_calls": [{"name": "read_file", "args": {"file_path": "/skills/x"}, "id": "s"}]},
        {"type": "tool", "tool_call_id": "s", "content": "说明"},
        {"type": "tool", "tool_call_id": "t", "content": "查到数据"},
    ]
    params = {"tools": [{"name": "lookup", "description": "工具"}]}
    cb.on_chat_model_start({}, [messages], run_id=1, invocation_params=params)
    cb.on_chat_model_start({}, [[]], run_id=2)
    cb.on_llm_error(RuntimeError("绝密"), run_id=2)
    metadata = {"input_tokens": 20, "input_token_details": {"cache_read": 12}}
    cb.on_llm_end(SimpleNamespace(generations=[[SimpleNamespace(message=SimpleNamespace(usage_metadata=metadata))]]), run_id=1)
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
    from utils.agents.context_tokens import _encoder
    from utils.configs import EnvConfig

    tokenizer = tokenizers.Tokenizer(tokenizers.models.WordLevel({"测试分词": 0}))
    path = tmp_path / "tokenizer.json"
    tokenizer.save(str(path))
    monkeypatch.setattr(EnvConfig, "ADVAN_MODEL", "offline-test")
    monkeypatch.setenv("FRONTIER_TOKENIZER_JSON", str(path))
    _encoder.cache_clear()
    try:
        assert text_tokens("测试分词", "offline-test") == 1
        assert text_tokens("测试分词", "other") == 4
    finally:
        _encoder.cache_clear()


def test_usage_calibration_only_reserves_more_within_current_main_model_turn():
    from utils.agents.usage import collect_run_usage, current_input_margin

    with collect_run_usage() as cb:
        cb.on_chat_model_start({}, [[{"role": "user", "content": "问"}]], run_id=1,
                               tags=["frontier:main"], metadata={"ls_model_name": "demo"})
        cb.on_llm_end(SimpleNamespace(generations=[[SimpleNamespace(
            message=SimpleNamespace(usage_metadata={"input_tokens": 50}))]]), run_id=1)
        assert current_input_margin("demo") == 1.5
        assert current_input_margin("other") == 1
    assert current_input_margin("demo") == 1
