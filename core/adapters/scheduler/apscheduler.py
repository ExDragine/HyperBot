"""The only Clockwork component that knows APScheduler objects or events."""
import asyncio
import json
import logging
import time

from apscheduler.events import EVENT_JOB_MISSED
from apscheduler.jobstores.base import JobLookupError

from core.contracts.tasks import Task

logger = logging.getLogger(__name__)


class APSchedule:
    def __init__(self, scheduler):
        self.scheduler = scheduler
        self.execute = None
        self.record = None
        self.jobs: set[str] = set()

    def bind(self, execute, record):
        self.execute, self.record = execute, record
        self.scheduler.add_listener(self._missed, EVENT_JOB_MISSED)

    def install(self, task: Task):
        if self.execute is None:
            raise RuntimeError("Missing task executor")
        self.scheduler.add_job(
            func=self.execute, trigger=task.trigger_type, id=task.job_id, args=[task.job_id],
            misfire_grace_time=task.misfire_grace_time, replace_existing=True, **json.loads(task.trigger_args),
        )
        self.jobs.add(task.job_id)
        if not task.enabled:
            self.scheduler.pause_job(task.job_id)

    def remove(self, job_id):
        try:
            self.scheduler.remove_job(job_id)
        except JobLookupError:
            pass
        self.jobs.discard(job_id)

    def next_run(self, job_id):
        job = self.scheduler.get_job(job_id)
        when = getattr(job, "next_run_time", None)
        return int(when.timestamp()) if when else None

    def _missed(self, event):
        if event.job_id not in self.jobs or self.record is None:
            return
        when = event.scheduled_run_time
        asyncio.create_task(self.record(
            job_id=event.job_id, status="missed", execution_time=int(time.time()),
            scheduled_time=int(when.timestamp()) if when else None,
        ))


def schedule_preparation(scheduler, job_id, when, callback, manager):
    """A transient cache warmup has no delivery or durable task state."""
    scheduler.add_job(
        func=callback, trigger="date", run_date=when, args=[manager], id=f"{job_id}_prepare",
        misfire_grace_time=3, replace_existing=True,
    )
