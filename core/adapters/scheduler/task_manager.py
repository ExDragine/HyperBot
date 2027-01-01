"""Clockwork composition for the QQ host."""
import logging
from dataclasses import replace

from core.application.qq.milky_tools import resolve_qq_bot
from core.application.tasks.manager import TaskManager
from core.infrastructure.database.task_repository import SqlTaskRepository

from .apscheduler import APSchedule
from .calendar import JOB_ID, WINDOW

NEWS_HANDLER_MODULE = "core.adapters.news.scheduler"


async def _can_reach_group(account, groups):
    if len(groups) != 1:
        return False
    try:
        available = await resolve_qq_bot(account).get_group_list()
    except Exception as exc:
        logging.getLogger(__name__).warning("无法核对自动任务目标群: %s", type(exc).__name__)
        return False
    return any(str(group.group_id) == str(groups[0]) for group in available)


def build_task_manager(scheduler, engine):
    schedule = APSchedule(scheduler)
    manager = TaskManager(SqlTaskRepository(engine), schedule, _can_reach_group, windows={JOB_ID: WINDOW})
    schedule.bind(manager.run_task_now, manager.log_execution)
    return manager


async def migrate_news_handler(manager: TaskManager) -> None:
    """Resolve historical handler paths before restoring jobs."""
    legacy = {"plugins.news.scheduler", "plugins.clockwork.task_handlers", "hyperbot.adapters.news.scheduler"}
    for task in await manager.list_tasks(include_archived=True):
        if task.job_id != "daily_news" and not (task.handler_function == "daily_news" and task.handler_module in legacy):
            continue
        if (task.handler_module, task.handler_function) == (NEWS_HANDLER_MODULE, "daily_news"):
            continue
        async with manager.store.edit(task.job_id) as state:
            if state.task == task:
                state.task = replace(task, handler_module=NEWS_HANDLER_MODULE, handler_function="daily_news")
