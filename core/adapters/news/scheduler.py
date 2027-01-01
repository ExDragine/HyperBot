"""Clockwork adapter for the standalone news plugin."""

import datetime as dt
from pathlib import Path
from zoneinfo import ZoneInfo

from nonebot import logger

from core.application.news.editor import NewsEditor
from core.application.news.schemas import Edition
from core.application.news.service import NewsService
from core.bridge.client import AcpRuntime
from core.infrastructure.paths import deployment_option, state_dir

from .config import load_news_config
from .deepseek import DeepSeekEvidence
from .delivery import deliver
from .rendering import render_image
from .repository import NewsRepository


def edition_for(now, cfg, namespace="published"):
    local = now.astimezone(ZoneInfo(cfg.timezone))
    morning = local.replace(hour=9, minute=0, second=0, microsecond=0)
    evening = morning.replace(hour=21)
    slot = max((time for time in (morning, evening) if time <= local), default=evening - dt.timedelta(days=1))
    return Edition(cfg.board, slot, window_hours=cfg.window_hours, namespace=namespace)


def context():
    cfg = load_news_config()
    repo = NewsRepository(Path(deployment_option("HYPERBOT_NEWS_DB") or state_dir(".") / "news.db"))
    service = NewsService(repo, None, NewsEditor(cfg, runtime=AcpRuntime(), evidence=DeepSeekEvidence()), cfg)
    return cfg, repo, service


async def generate(namespace="published", now=None):
    cfg, repo, service = context()
    await repo.initialize()
    if not cfg.enabled:
        raise RuntimeError("news plugin disabled")
    await repo.prune(cfg.retention_days)
    edition = edition_for(now or dt.datetime.now(dt.UTC), cfg, namespace)
    report = await service.generate_report(edition)
    if report.get("image") is None:
        try:
            image = await render_image(report, cfg.render_timeout)
            await repo.set_image(report["id"], image)
            report = await repo.get(report["id"])
        except Exception as exc:
            logger.warning(f"新闻图片渲染失败，将使用文本降级投递: {type(exc).__name__}")
    return cfg, repo, report


async def daily_news(job_id="daily_news", **_kwargs):
    from core.bootstrap.services import task_manager
    from core.contracts.tasks import TaskRunResult

    cfg, repo, report = await generate()
    groups = _kwargs.get("group_ids")
    if groups is None:
        groups = await task_manager().get_task_groups(job_id)
    sent = await deliver(repo, report, groups, cfg)
    states = await repo.deliveries(report["id"])
    delivered = {item["target"] for item in states if item["state"] == "sent"}
    state_text = ",".join(f"{item['target']}:{item['state']}" for item in states)
    return TaskRunResult(
        status="success" if all(str(group) in delivered for group in groups) else "failed",
        groups_sent=sent,
        messages_sent=len(sent),
        output_summary=f"news {report['status']}; sent={len(sent)}/{len(groups)}; {state_text}",
    )
