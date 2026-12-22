"""Run-local Harness controls for the QQ adapter. No tool payloads enter telemetry."""

from collections import Counter

from hyperbot.core import check_payload
from opentelemetry import trace
from pydantic_ai import ModelRetry
from pydantic_ai.capabilities import AbstractCapability, on_event
from pydantic_ai.messages import CompactionEndEvent
from pydantic_ai_harness import ReportStaleFiles, WarnOnCacheBusts
from pydantic_ai_harness.compaction import ContextUsageMeasuredEvent, ReportContextUsage
from pydantic_ai_harness.file_system import FileReadEvent, FileWrittenEvent
from pydantic_ai_harness.warn_on_cache_busts import CacheBustDetectedEvent, CacheNotEnabledEvent

from .usage import record_harness_event


def _metric(kind, **values):
    record_harness_event(kind, values)
    span = trace.get_current_span()
    if span.is_recording():
        span.add_event(f"hyperbot.{kind}", attributes=values)


def report_skipped_skills(catalog):
    for reason, count in Counter(item.reason for item in catalog.skipped).items():
        _metric("skill_skipped", reason=reason, count=count)


class _Observations(AbstractCapability):
    @on_event(ContextUsageMeasuredEvent)
    async def context(self, ctx, event):
        _metric(
            "context",
            estimated_tokens=event.used_tokens,
            window_tokens=event.window_tokens,
            resolved=event.resolved,
            fraction=event.fraction,
        )

    @on_event(CompactionEndEvent)
    async def compacted(self, ctx, event):
        record = event.record
        _metric(
            "compaction",
            reason=record.reason,
            handler=record.handler,
            before=record.messages_before,
            after=record.messages_after,
        )

    @on_event(CacheBustDetectedEvent)
    async def cache_drop(self, ctx, event):
        _metric(
            "cache_drop",
            reason=event.reason,
            read_tokens=event.cache_read_tokens,
            missed_tokens=event.missed_tokens,
            step=event.step,
        )

    @on_event(CacheNotEnabledEvent)
    async def no_cache(self, ctx, event):
        _metric("cache_not_enabled", input_tokens=event.input_tokens, step=event.step)


def monitoring(window=None):
    return [
        _Observations(),
        WarnOnCacheBusts(warn=False),
        ReportContextUsage(context_window=window, fallback_context_window=60_000, measure_after_compaction=True),
    ]


def stale_files():
    return ReportStaleFiles(max_tracked_files=24, max_reported_files=6, max_checked_bytes=2 << 20)


class VerifyWorkspace(AbstractCapability):
    """Require a read-back of the last write. No shell, test runner or extra model call."""

    retry_hint = (
        "A file changed or became unavailable after your edit. Read it again before reporting the "
        "current state. Do not overwrite another change or claim the previous version was delivered."
    )

    def __init__(self, workspace, hosted):
        self.workspace = workspace
        self.hosted = hosted
        self.versions = dict(hosted.row.get("file_versions", {})) if hosted else {}
        self.conflicts = set()

    async def _record(self, path, revision):
        self.versions[path] = revision
        self.conflicts.discard(path)
        if self.hosted:
            turn = self.hosted
            await turn.check()
            check_payload(turn.a, path)

            def save(state):
                turn.active(state).setdefault("file_versions", {})[path] = revision

            await turn.host._db(turn.a, save, item=turn.task.id)

    @on_event(FileWrittenEvent)
    async def changed(self, ctx, event):
        path = await ctx.workspace.resolve(event.path, base=event.root_dir)
        await self._record(path, event.content_hash)

    @on_event(FileReadEvent)
    async def reviewed(self, ctx, event):
        path = await ctx.workspace.resolve(event.path, base=event.root_dir)
        if path in self.conflicts:
            # A fresh read permits reporting the *new* state, never restoring the old permit.
            await self._record(path, event.content_hash)

    async def current(self):
        for path, version in list(self.versions.items()):
            if await self.workspace.revision(path) != version:
                self.conflicts.add(path)
        return not self.conflicts

    async def before_output_process(self, ctx, *, output_context, output):
        if isinstance(output, str) and not await self.current():
            raise ModelRetry(self.retry_hint)
        return output
