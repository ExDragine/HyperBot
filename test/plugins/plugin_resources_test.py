# ruff: noqa: S101
"""Plugin-owned resources resolve independently of the process working directory."""

from unittest.mock import AsyncMock

import pytest


@pytest.mark.asyncio
async def test_toolbox_loads_and_caches_its_menu_from_another_directory(monkeypatch, tmp_path):
    from plugins.toolbox import menu

    calls = []

    async def render(surface):
        calls.append(surface)
        return b"rendered-menu"

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(menu, "_vep_menu_cache", None)
    monkeypatch.setattr(menu, "surface_to_image", render)
    surface = menu.card_page("VE 专业模式参数", menu.VEP_PARAMETERS)
    assert await menu._get_vep_menu(surface) == b"rendered-menu"
    assert await menu._get_vep_menu(surface) == b"rendered-menu"
    assert calls == [surface]
    assert all(term in surface.text() for term in ("6 生物", "13 WPD", "1 火点", "8 温克尔Ⅲ", "animoff"))



def test_clockwork_daily_news_is_a_compatibility_wrapper():
    from plugins.clockwork import task_handlers

    assert callable(task_handlers.daily_news)


@pytest.mark.asyncio
async def test_agent_reads_its_reply_prompt_from_another_directory(monkeypatch, tmp_path):
    from plugins.agent import gateway

    class History:
        async def count_group_messages_since(self, **kwargs):
            return 0

        async def latest_group_role_message_time(self, **kwargs):
            return None

    async def decide(self, messages, questions):
        from utils.decision import DecisionResult

        question = questions["should_reply"]
        assert question["type"] == "predicate"
        assert "probability above 0.5" in question["instructions"]
        assert 'Reply "true"' not in question["instructions"]
        assert 'Reply "false"' not in question["instructions"]
        assert "帮我" in messages
        return DecisionResult(answers={"should_reply": {"type": "predicate", "probability": 1.0}}, provider="test", latency_ms=0)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(gateway.storage, "messages_db", History())
    monkeypatch.setattr(gateway.LLMDecisionProvider, "decide", decide)
    monkeypatch.setattr(gateway, "_reply_check_next_at", {})
    history = AsyncMock(return_value=[{"content": "帮我解释这条报错"}])
    assert await gateway._reply_check_should_reply(123, "帮我解释这条报错", history)
