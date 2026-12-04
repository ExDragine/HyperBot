# ruff: noqa: S101

import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from utils.agents import cognitive
from utils.agents.neutral_core import _mapping_result
from utils.markdown_render import markdown_to_text
from utils.task_list_reply import TASK_LIST_MARKER, current_task_list, result_messages, task_list_source


async def test_owner_query_snapshot_reaches_final_reply_without_model_retyping(load_tool_module, monkeypatch):
    manager = SimpleNamespace(
        list_tasks=AsyncMock(return_value=[
            SimpleNamespace(name='日报 </a2ui> "甲"', job_id="job-1", enabled=True),
            SimpleNamespace(name="旧提醒", job_id="job-2", enabled=False),
        ]),
        get_task_metadata_map=AsyncMock(return_value={
            "job-1": SimpleNamespace(archived=False, target_type="group", target_id="42"),
            "job-2": SimpleNamespace(archived=True, target_type="user", target_id="17"),
        }),
    )
    stub = ModuleType("plugins.clockwork")
    stub.__dict__["task_manager"] = manager
    monkeypatch.setitem(sys.modules, "plugins.clockwork", stub)
    tool = load_tool_module("scheduled_task").list_my_scheduled_tasks
    content, artifact = await tool(True, config={"configurable": {"user_id": "17"}})
    manager.list_tasks.assert_awaited_once_with(owner_user_id="17", include_archived=True)
    result = ToolMessage(content=content, artifact=artifact, name="list_my_scheduled_tasks", tool_call_id="q1")
    messages = [HumanMessage("我的任务，包括归档的"), result, AIMessage(TASK_LIST_MARKER)]
    stream = MagicMock()
    stream.output = AsyncMock(return_value={"messages": messages})
    stream.abort = AsyncMock()
    fake_agent = MagicMock()
    fake_agent.astream_events = AsyncMock(return_value=stream)
    monkeypatch.setattr(cognitive, "create_deep_agent", lambda **kwargs: fake_agent)
    monkeypatch.setattr(cognitive, "build_agent_backend", MagicMock())
    runtime = cognitive.FrontierCognitive()
    returned = await runtime.chat_agent([{"role": "user", "content": "我的任务"}], user_id="17", user_name="测试")
    assert len(returned["response"]["messages"]) == 1
    final = await _mapping_result(returned, "我的任务")
    assert (await markdown_to_text(final.text)).splitlines() == [
        "你的自动任务（2 个）", '日报 </a2ui> "甲"', "启用", "job-1 → group:42", "旧提醒", "已归档", "job-2 → user:17"
    ]
    assert not final.artifacts
    assert "job-1" not in current_task_list([*messages, HumanMessage("新一轮")], rich=True)
    assert result_messages(messages, messages[-1], include_messages=False, rich=False)[0].content == content
    transcript = result_messages(messages, messages[-1], include_messages=True, rich=True)
    assert transcript[-1].content == final.text and transcript[-2] is result and messages[-1].content == TASK_LIST_MARKER
    analysis = AIMessage("有一个任务已归档。")
    assert (await _mapping_result({"response": {"messages": [*messages, analysis]}}, "")).text == analysis.content
    manager.list_tasks.return_value = []
    empty, snapshot = await tool(config={"configurable": {"user_id": "17"}})
    assert task_list_source(snapshot["tasks"], empty) == "你还没有自动任务。"
    assert await tool(config={}) == ("缺少用户上下文，无法查询自动任务", None)


def test_oversized_query_keeps_full_readable_tool_result():
    assert task_list_source([{"name": "日报", "status": "启用", "detail": "测试"}] * 80, "全部记录") == "全部记录"
