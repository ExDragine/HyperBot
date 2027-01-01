# ruff: noqa: S101

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from nonebot.adapters.milky.bot import Bot
from nonebot.adapters.milky.event import MessageEvent
from nonebot.adapters.milky.message import Message

from core.infrastructure.database.tasks import ScheduledTaskMetadata, TaskConfig, TaskExecutionHistory
from plugins.clockwork import task_commands


@pytest.fixture
def manager(monkeypatch):
    task = TaskConfig(
        job_id="job_17",
        name="日报 <甲>",
        description="按时汇总",
        handler_module="daily",
        handler_function="run",
        trigger_type="interval",
        trigger_args='{"hours":2}',
        enabled=False,
        total_runs=2,
        success_runs=1,
        failed_runs=1,
    )
    metadata = ScheduledTaskMetadata(
        job_id="job_17",
        owner_user_id="17",
        target_type="group",
        target_id="42",
        archived=True,
        prompt="保留 **原文**\n<按钮>",
    )
    record = TaskExecutionHistory(
        job_id="job_17",
        execution_time=1,
        status="failed",
        duration_ms=0,
        error_message="错误样例",
        output_summary="部分输出",
    )
    manager = AsyncMock()
    manager.list_tasks.return_value = [task]
    manager.get_task_metadata_map.return_value = {"job_17": metadata}
    manager.get_task.return_value = task
    manager.get_task_metadata.return_value = metadata
    manager.get_task_groups.return_value = [42, 43]
    manager.user_can_manage_task.return_value = True
    manager.get_execution_history.return_value = [record]
    manager.get_task_statistics.return_value = {
        "name": task.name,
        "job_id": task.job_id,
        "total_runs": 2,
        "success_runs": 1,
        "failed_runs": 1,
        "success_rate": 0.5,
        "last_run_time": None,
        "next_run_time": None,
        "recent_history": [{"execution_time": 1, "status": "failed", "duration_ms": 0}],
    }
    monkeypatch.setattr(task_commands, "get_task_manager", lambda: manager)
    return manager


async def dispatch(text, user_id):
    event = Mock(spec=MessageEvent, get_user_id=lambda: user_id)
    bot = Mock(spec=Bot, adapter=SimpleNamespace(get_name=lambda: "Milky"), config=SimpleNamespace(superusers={"milky:1"}))
    await task_commands.handle_task_command(bot, event, Message(text.partition(" ")[2]))


@pytest.mark.parametrize(
    ("command", "user_id", "fields"),
    [
        ("/task", "17", ("定时任务命令", "/task my [all]", "/task info <job_id>")),
        ("/任务 我的 all", "17", ("日报 <甲>", "已归档", "job_17", "group:42", "下次执行", "**原文**")),
        ("/task list disabled", "1", ("定时任务", "已归档", "interval · hours=2", "成功/失败：1/1")),
        (
            "/task info job_17",
            "17",
            ("任务详情", "日报 <甲>", "daily.run", "42, 43", "50.0%", "保留 **原文**\n<按钮>"),
        ),
        ("/task history job_17 5", "17", ("执行历史", "FAILED", "耗时：0 ms", "错误样例", "部分输出")),
        ("/task stats job_17", "17", ("任务统计", "job_17", "50.0%", "从未执行", "FAILED · 0 ms")),
    ],
)
async def test_query_commands_send_one_card(manager, command_card_texts, command, user_id, fields):
    await dispatch(command, user_id)
    assert len(command_card_texts) == 1
    assert all(field in command_card_texts[0] for field in fields)
    if "我的" in command:
        manager.list_tasks.assert_awaited_once_with(owner_user_id="17", include_archived=True)
    if "disabled" in command:
        manager.list_tasks.assert_awaited_once_with(enabled=False, include_archived=True)
    if "job_17" in command:
        manager.user_can_manage_task.assert_awaited_once_with("job_17", "17", False)


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("/task list", "普通用户"),
        ("/task info", "用法"),
        ("/task info job_17", "没有权限"),
        ("/task my", "你还没有自动任务"),
        ("/task pause job_17", "已暂停"),
        ("/task history job_17", "没有执行历史"),
        ("/task history job_17 abc", "正整数"),
    ],
)
async def test_operation_and_empty_messages_stay_plain(
    manager, command_card_texts, unimessage_text_sends, command, expected
):
    import nonebot_plugin_alconna

    sent = unimessage_text_sends(nonebot_plugin_alconna)
    manager.user_can_manage_task.return_value = not command.startswith("/task info")
    manager.list_tasks.return_value = []
    manager.get_execution_history.return_value = []
    await dispatch(command, "17")
    assert not command_card_texts
    assert len(sent) == 1 and expected in sent[0]
    if expected == "没有权限":
        manager.get_task.assert_not_awaited()
    if expected == "普通用户":
        manager.list_tasks.assert_not_awaited()


async def test_long_task_list_paginates_without_repeating_or_dropping_rows(monkeypatch, manager, command_card_texts):
    task = manager.list_tasks.return_value[0]
    manager.list_tasks.return_value = [
        replace(task, **{"name": f"任务-{i:02}", "job_id": f"id-{i:02}"}) for i in range(41)
    ]
    await dispatch("/task my", "17")
    assert len(command_card_texts) == 3
    for i, text in enumerate(command_card_texts, 1):
        assert f"第 {i}/3 页" in text
    assert [line for page in command_card_texts for line in page.splitlines() if line.startswith("任务-")] == [
        f"任务-{i:02}" for i in range(41)
    ]


@pytest.mark.parametrize("render_fails", [False, True])
async def test_card_delivery_sends_png_or_literal_fields(monkeypatch, render_fails):
    from unittest.mock import Mock

    from core.adapters.milky import alconna, command_cards

    transport = Mock()
    transport.image.return_value.send = AsyncMock()
    transport.text.return_value.send = AsyncMock()
    monkeypatch.setattr(alconna, "UniMessage", transport)
    render = (
        AsyncMock(side_effect=RuntimeError("browser unavailable")) if render_fails else AsyncMock(return_value=b"PNG")
    )
    page = command_cards.card_page("任务详情", [command_cards.CardRow("<日报>", "保留 **内容**\n正文", "已归档")])
    await command_cards.send_card_page(page, render=render)
    render.assert_awaited_once_with(page)
    if render_fails:
        transport.text.assert_called_once_with("任务详情\n<日报>\n已归档\n保留 **内容**\n正文")
        transport.image.assert_not_called()
    else:
        transport.image.assert_called_once_with(raw=b"PNG")
        transport.text.assert_not_called()


async def test_ambiguous_image_send_never_replays_as_text(monkeypatch):
    from unittest.mock import Mock

    from core.adapters.milky import alconna, command_cards

    transport = Mock()
    transport.image.return_value.send = AsyncMock(side_effect=TimeoutError)
    monkeypatch.setattr(alconna, "UniMessage", transport)
    with pytest.raises(TimeoutError):
        await command_cards.send_card_page(
            command_cards.card_page("模型", [command_cards.CardRow("对话模型", "GPT")]),
            render=AsyncMock(return_value=b"PNG"),
        )
    transport.text.assert_not_called()


async def test_manual_run_reports_failure_to_qq(manager, unimessage_text_sends):
    import nonebot_plugin_alconna

    from core.contracts.tasks import TaskRunResult

    sent = unimessage_text_sends(nonebot_plugin_alconna)
    manager.run_task_now.return_value = TaskRunResult(status="failed")
    await dispatch("/task run job_17", "17")
    assert "失败" in sent[0] and "已运行" not in sent[0]
