# ruff: noqa: S101

from types import SimpleNamespace
from unittest.mock import AsyncMock, create_autospec

from core.contracts import ConversationRef
from core.contracts.agent_context import AgentContext
from core.contracts.qq import QqServices, ScheduledTasks
from core.contracts.transcript import TurnMessage
from core.infrastructure.rendering.markdown_render import markdown_to_text
from core.infrastructure.rendering.task_list_reply import (
    TASK_LIST_MARKER,
    current_task_list,
    result_messages,
    task_list_source,
)
from core.runtime import cognitive
from core.runtime.runtime_gateway import normalize_result


async def test_task_management_rechecks_owner_on_injected_host(load_tool_module):
    manager = create_autospec(ScheduledTasks, instance=True, spec_set=True)
    manager.user_can_manage_task.side_effect = [True, False]
    manager.disable_task.return_value = True
    services = create_autospec(QqServices, instance=True, spec_set=True)
    services.task_manager.return_value = manager
    chat = ConversationRef("qq", "99", "group", "42")
    context = AgentContext("17", 42, conversation=chat, qq_services=services)
    pause = load_tool_module("scheduled_task").pause_my_scheduled_task

    assert await pause("job-1", context=context) == "任务 job-1 已暂停"
    assert await pause("job-1", context=context) == "没有权限管理任务 job-1"
    assert [call.args for call in manager.user_can_manage_task.await_args_list] == [("job-1", "17")] * 2
    manager.disable_task.assert_awaited_once_with("job-1")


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
    from core.bootstrap import services

    monkeypatch.setattr(services.host(), "tasks", manager)
    tool = load_tool_module("scheduled_task").list_my_scheduled_tasks
    content, artifact = await tool(True, context=AgentContext(user_id='17'))
    manager.list_tasks.assert_awaited_once_with(owner_user_id="17", include_archived=True)
    result = TurnMessage(role="tool", content=content, artifact=artifact, name="list_my_scheduled_tasks", tool_call_id="q1")
    messages = [TurnMessage(role="user", content="我的任务，包括归档的"), result, TurnMessage(role="assistant", content=TASK_LIST_MARKER)]
    monkeypatch.setattr("core.runtime.pydantic_runtime.run_pydantic", AsyncMock(return_value={"messages": messages}))
    runtime = cognitive.ChatEngine()
    returned = await runtime.chat_agent([{"role": "user", "content": "我的任务"}], user_id="17", user_name="测试")
    assert len(returned["response"]["messages"]) == 1
    final = await normalize_result(returned, "我的任务")
    assert (await markdown_to_text(final.text)).splitlines() == [
        "自动任务（2 项）", '日报 </a2ui> "甲"', "启用", "job-1 → group:42", "旧提醒", "已归档", "job-2 → user:17"
    ]
    assert not final.artifacts
    assert "job-1" not in current_task_list([*messages, TurnMessage(role="user", content="新一轮")], rich=True)
    assert result_messages(messages, messages[-1], include_messages=False, rich=False)[0].content == content
    transcript = result_messages(messages, messages[-1], include_messages=True, rich=True)
    assert transcript[-1].content == final.text and transcript[-2] is result and messages[-1].content == TASK_LIST_MARKER
    analysis = TurnMessage(role="assistant", content="有一个任务已归档。")
    assert (await normalize_result({**returned, "response": {"messages": [*messages, analysis]}}, "")).text == analysis.content
    manager.list_tasks.return_value = []
    empty, snapshot = await tool(context=AgentContext(user_id='17'))
    assert task_list_source(snapshot["tasks"], empty) == "你还没有自动任务。"
    assert await tool(context=AgentContext()) == ("缺少用户上下文，无法查询自动任务", None)


def test_oversized_query_keeps_full_readable_tool_result():
    assert task_list_source([{"name": "日报", "status": "启用", "detail": "测试"}] * 80, "全部记录") == "全部记录"
