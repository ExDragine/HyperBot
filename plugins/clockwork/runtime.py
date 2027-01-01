from nonebot import get_driver, logger, require

from core.adapters.scheduler.task_manager import NEWS_HANDLER_MODULE, migrate_news_handler
from core.infrastructure.database import get_engine
from core.infrastructure.http_client import register_http_shutdown

driver = get_driver()
register_http_shutdown(driver)
require("nonebot_plugin_apscheduler")
require("nonebot_plugin_alconna")
from nonebot_plugin_apscheduler import scheduler  # noqa: E402

from core.bootstrap.services import configure_tasks, host  # noqa: E402

from . import agent_task_handler, new_year, task_commands, task_handlers  # noqa: E402, F401, I001


@driver.on_startup
async def init_task_system():
    """启动时初始化任务系统"""
    logger.info("正在初始化定时任务管理系统...")

    config = host(driver).configuration()
    task_manager = configure_tasks(scheduler, get_engine())
    await task_manager.store.prepare()
    await migrate_news_handler(task_manager)
    await task_manager.restore()

    try:
        await new_year.register(task_manager, scheduler)
    except Exception:
        logger.exception("注册元旦祝福任务失败")

    if await task_manager.get_task("nrc_merchant_alert") is None:
        await task_manager.register_task(
            job_id="nrc_merchant_alert",
            name="远行商人商品提醒推送",
            handler_module="plugins.clockwork.task_handlers",
            handler_function="nrc_merchant_alert",
            trigger_type="cron",
            trigger_args={"hour": "8,12,16,20", "minute": "10"},
            group_ids=[int(group_id) for group_id in config.NRC_MERCHANT_GROUP_ID],
            description="每天定时检测远行商人是否上架目标商品（国王球、棱镜球、炫彩精灵蛋、祝福项坠、首领血脉秘药），有则推送提醒",
            metadata={
                "owner_user_id": "system",
                "target_type": "group",
                "target_id": ",".join(str(g) for g in config.NRC_MERCHANT_GROUP_ID) or "0",
                "prompt": "",
                "created_from": "system",
            },
        )
        logger.info("NRC 远行商人商品提醒推送已注册（cron: 8,12,16,20:10 Asia/Shanghai）")

    try:
        existing_news = await task_manager.get_task("daily_news")
        if existing_news is None:
            await task_manager.register_task(
                job_id="daily_news", name="每日新闻", handler_module=NEWS_HANDLER_MODULE,
                handler_function="daily_news", trigger_type="cron",
                trigger_args={"hour": "9,21", "minute": "0", "timezone": "Asia/Shanghai"},
                group_ids=[int(group_id) for group_id in config.NEWS_SUMMARY_GROUP_ID],
                description="调用主 Agent 的每日新闻技能，证据校验与归档后逐目标投递",
                misfire_grace_time=900,
            )
        logger.info("每日新闻任务已接入日报调度器；已有时间、启停状态和群组保持不变")
    except Exception as exc:
        logger.warning(f"初始化每日新闻任务失败: {exc}")

    logger.info("定时任务管理系统初始化完成！")
