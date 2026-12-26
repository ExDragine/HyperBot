"""Bind Harness compaction to the evidence available in this run."""

import json
from collections import Counter
from dataclasses import replace
from hashlib import sha256

from pydantic_ai import messages as pai
from pydantic_ai.capabilities import AbstractCapability, on_event
from pydantic_ai_harness.compaction import (
    ClampOversizedMessages,
    DeduplicateFileReads,
    SlidingWindowCompaction,
    TieredCompaction,
)
from pydantic_ai_harness.file_system import FileReadEvent

from .session_context import split_history


class FilePageCompaction(AbstractCapability):
    """Only a second successful read of the same, unchanged page supersedes it."""

    def __init__(self, window: int | None):
        self.sliding = SlidingWindowCompaction(keep_messages=12, receipts=True)
        self.target = max(1, int((window or 60_000) * 0.6))
        self.versions: dict[str, tuple[str, str, str] | None] = {}

    @on_event(FileReadEvent)
    async def read(self, ctx, event):
        if event.tool_name == "read_file" and (identity := event.tool_call_id):
            # FileSystem emits this event only after a successful read. The path
            # is resolved relative to root_dir and the hash covers the whole file.
            version = (event.root_dir, event.path, event.content_hash)
            self.versions[identity] = version if identity not in self.versions else None

    def _page_keys(self, messages):
        calls = Counter()
        returns = {}
        for message in messages:
            for part in message.parts:
                if isinstance(part, pai.ToolCallPart):
                    calls[part.tool_call_id] += 1
                elif isinstance(part, pai.ToolReturnPart) and part.tool_name == "read_file":
                    key = part.tool_call_id
                    returns[key] = part if key not in returns else None

        keys = {}
        for identity, part in returns.items():
            version = self.versions.get(identity)
            if not version or calls[identity] != 1 or part is None or part.outcome != "success":
                continue
            # Some errors are ordinary text. Only accept a versioned text page
            # and require identical returned bytes even after tool output limits.
            if isinstance(part.content, str) and version[-1] in part.content.partition("\n")[0]:
                keys[identity] = (*version, sha256(part.content.encode()).hexdigest())
        return keys

    async def compact_history(self, ctx, request):
        # A previous QQ question is a UserPromptPart too. Give the SDK only
        # live messages so preserve_first_user_message protects this request.
        prior, live = split_history(request.messages)
        if not prior:
            return await self._compact_live(ctx, request)
        result = await self._compact_live(ctx, replace(request, messages=live))
        if result is not None:
            # A merged first request may have lost some prior parts. Let core
            # match the unchanged tail against the actual input.
            return replace(result, kept_from=None)
        # Only the revocable prefix needs to go. Keep every live tool pair.
        return await SlidingWindowCompaction(
            keep_messages=len(live), preserve_first_user_message=False, receipts=True,
        ).compact_history(ctx, request)

    async def _compact_live(self, ctx, request):
        # An actual rejection outranks our estimate. TieredCompaction can skip
        # every tier if the estimate fits, even on a provider context overflow.
        if request.reason == "context_overflow" or not self.versions:
            return await self.sliding.compact_history(ctx, request)
        pages = self._page_keys(request.messages)
        if len(pages) == len(set(pages.values())):
            return await self.sliding.compact_history(ctx, request)

        def file_key(call):
            if call.tool_name != "read_file" or not (page := pages.get(call.tool_call_id)):
                return None
            args = call.args_as_dict()
            return json.dumps([*page, args.get("offset", 1), args.get("limit")])

        return await TieredCompaction(
            tiers=[DeduplicateFileReads(file_key=file_key), self.sliding], target_tokens=self.target,
        ).compact_history(ctx, request)


class ClampPlainReplies(ClampOversizedMessages):
    """Keep QQ history, citations, provider-signed parts and tool arguments intact."""

    async def compact(self, messages, ctx):
        def eligible(message):
            return (
                isinstance(message, pai.ModelResponse)
                and set(message.provider_details or ()) <= {"finish_reason", "service_tier", "timestamp"}
                and all(
                    isinstance(p, pai.ToolCallPart)
                    or (type(p) is pai.TextPart and not (p.citations or p.provider_details or p.id))
                    for p in message.parts
                )
            )

        selected = [m for m in messages if eligible(m)]
        if not selected:
            return messages
        clamped = iter(await super().compact(selected, ctx))
        return [next(clamped) if eligible(m) else m for m in messages]
