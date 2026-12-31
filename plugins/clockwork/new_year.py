"""One-time calendar New Year broadcast. No model or user-controlled recipients."""

import asyncio
from datetime import datetime, timedelta

from nonebot import get_bots, logger
from nonebot.adapters.milky import Bot
from nonebot_plugin_alconna import Target, Text, UniMessage

from utils.configs import EnvConfig
from utils.timeutil import SHANGHAI

from .task_models import TaskRunResult

JOB_ID = "new_year_2027"
MIDNIGHT = datetime(2027, 1, 1, tzinfo=SHANGHAI)
GRACE_SECONDS = 30
PREPARE_AT = MIDNIGHT - timedelta(seconds=10)
_prepared: dict[str, tuple[Bot, list[int]]] = {}


def now():
    return datetime.now(SHANGHAI)


async def register(manager):
    if now() >= MIDNIGHT:
        return
    if await manager.get_task(JOB_ID) is None:
        await manager.register_task(
            job_id=JOB_ID,
            name="2027 元旦祝福",
            description="北京时间零点向所有允许使用 HyperBot 的群发送新年快乐",
            handler_module=__name__,
            handler_function="broadcast",
            trigger_type="date",
            trigger_args={"run_date": MIDNIGHT.isoformat()},
            group_ids=[],
            misfire_grace_time=GRACE_SECONDS,
        )
    if now() < PREPARE_AT:
        manager.scheduler.add_job(
            prepare,
            "date",
            run_date=PREPARE_AT,
            args=[manager],
            id=f"{JOB_ID}_prepare",
            misfire_grace_time=3,
            replace_existing=True,
        )


def due():
    return MIDNIGHT <= now() < MIDNIGHT + timedelta(seconds=GRACE_SECONDS)


def _accounts():
    return sorted((b for b in get_bots().values() if isinstance(b, Bot)), key=lambda b: str(b.self_id))


async def prepare(manager):
    task = await manager.get_task(JOB_ID)
    if not task or not task.enabled or now() >= MIDNIGHT:
        return
    bots = _accounts()
    results = await asyncio.gather(*(_groups(bot) for bot in bots))
    for bot, ids in zip(bots, results, strict=True):
        if ids is not None and now() < MIDNIGHT:
            _prepared[str(bot.self_id)] = (bot, ids)


async def _groups(bot):
    try:
        async with asyncio.timeout(5):
            groups = await bot.get_group_list(no_cache=True)
            return [int(group.group_id) for group in groups]
    except Exception as exc:
        logger.warning("元旦祝福获取账号 {} 群列表失败: {}", bot.self_id, type(exc).__name__)
        return None


async def current_groups(bot):
    cached = _prepared.get(str(bot.self_id))
    if cached and cached[0] is bot:
        return cached[1]
    return await _groups(bot)


async def broadcast(*, job_id: str) -> TaskRunResult:
    if job_id != JOB_ID or not due():
        return TaskRunResult(status="skipped", reason="不在元旦零点投递时间内")
    bots = _accounts()

    lists = await asyncio.gather(*(current_groups(bot) for bot in bots))
    _prepared.clear()
    if not any(groups is not None for groups in lists):
        return TaskRunResult(status="failed", reason="无在线 Milky 账号或无法获取群列表")
    targets = {}
    for bot, groups in zip(bots, lists, strict=True):
        for gid in groups or ():
            if gid > 0 and EnvConfig.agent_group_allowed(gid):
                targets.setdefault(gid, bot)

    slots = asyncio.Semaphore(5)

    async def send(gid, bot):
        async with slots:
            if not due() or not EnvConfig.agent_group_allowed(gid):
                return None
            try:
                async with asyncio.timeout(8):
                    await UniMessage(Text("新年快乐")).send(target=Target.group(str(gid)), bot=bot)
                return gid
            except Exception as exc:
                logger.warning("元旦祝福群 {} 投递未确认: {}", gid, type(exc).__name__)
                return None

    results = await asyncio.gather(*(send(gid, bot) for gid, bot in targets.items()))
    sent = [gid for gid in results if gid is not None]
    incomplete = None in lists or len(sent) != len(targets)
    return TaskRunResult(
        status=("partial" if sent else "unknown") if incomplete else "success",
        groups_sent=sent,
        messages_sent=len(sent),
        output_summary=f"已确认 {len(sent)}/{len(targets)} 群，群列表获取失败 {lists.count(None)} 个账号",
    )
