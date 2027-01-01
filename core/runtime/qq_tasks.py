"""Explicit continuation for one authenticated QQ sender in one conversation.

Harness owns the SQLite schemas. Keep the stores outside model-visible mounts.
Only the current sender's own text can select a checkpoint.
"""

import asyncio
import hashlib
import json
import shutil
from dataclasses import dataclass, field, replace
from pathlib import Path
from time import time
from uuid import uuid4

from pydantic import ValidationError
from pydantic_ai import Conversation, DeferredToolRequests, DeferredToolResults
from pydantic_ai.messages import (
    CapabilityInstructionSource,
    InstructionBaselinePart,
    InstructionDeltaPart,
    ModelRequest,
    ToolAvailabilityDeltaPart,
    ToolReturnPart,
)
from pydantic_ai_harness import AskUser, StepPersistence
from pydantic_ai_harness.ask_user import TOOL_NAME, AskUserAnswer, AskUserRequest, AskUserResponse, ask_user_result
from pydantic_ai_harness.conversation_store import SqliteConversationStore
from pydantic_ai_harness.planning import InMemoryPlanStore, SqlitePlanStore
from pydantic_ai_harness.step_persistence import SqliteStepStore

from core.concurrency import remaining_agent_time
from core.contracts.recovery import CheckpointProvenance, GroupSources
from core.infrastructure.paths import state_dir
from core.runtime.pydantic_tools import LocalResult
from core.runtime.session_context import split_history

_EXPIRED = "当前会话没有你可继续的任务，或任务已过期。"
_RECOVER = "仅依据已完成的工具结果总结现有进展和未完成项。不要假设任何未确认操作已成功。"


def _execution_messages(messages):
    """Keep native parts but never persist revocable QQ history or delivery-only artifacts."""
    _, live = split_history(messages)
    result = []
    for message in live:
        if isinstance(message, ModelRequest):
            parts = [
                replace(p, metadata=None)
                if isinstance(p, ToolReturnPart) and isinstance(p.metadata, LocalResult) else p
                for p in message.parts
            ]
            message = replace(message, parts=parts)
        result.append(message)
    return result


def _resume_messages(messages):
    """Keep the SDK's call/return pairs, but let this QQ turn disclose its own tools and instructions."""
    # The SDK caches append-mode instructions (including the previous hour) in
    # the baseline as well as in deltas. Rebuild both from this turn's capabilities.
    result = []
    for message in messages:
        if isinstance(message, ModelRequest):
            parts = [
                part for part in message.parts
                if not isinstance(part, (InstructionBaselinePart, ToolAvailabilityDeltaPart)) and not (
                    isinstance(part, InstructionDeltaPart) and part.id is not None
                    and isinstance(part.id.source, CapabilityInstructionSource)
                )
            ]
            if not parts:
                continue
            message = replace(message, parts=parts, instructions=None)
        result.append(message)
    return result


class _QqSteps(SqliteStepStore):
    async def save_snapshot(self, snapshot):
        await super().save_snapshot(replace(snapshot, messages=_execution_messages(snapshot.messages)))


def _questions(requests):
    if not requests or requests.approvals or not requests.calls or any(c.tool_name != TOOL_NAME for c in requests.calls):
        raise ValueError("Expected only deferred questions")
    return [(call.tool_call_id, AskUserRequest.from_tool_call(call)) for call in requests.calls]


def _prompt(questions, code, *, group):
    lines = ["模型需要你补充信息。请勿提供密码或验证码。"]
    for _, request in questions:
        for q in request.questions:
            labels = " / ".join(option.label for option in q.options)
            lines.append(f"{q.question}（{labels}）")
    if group:
        lines.append("仅限发起人在本群 @ 我后操作。回答会公开，请勿填写私人信息。")
    lines.append(f"发送「继续任务 {code} 答案」，多题按顺序每行一答。发送「取消继续」放弃。")
    return "\n".join(lines)


def _answers(questions, text):
    values = [line.strip() for line in text.splitlines() if line.strip()]
    if len(values) != sum(len(request.questions) for _, request in questions):
        return None
    calls = {}
    for identity, request in questions:
        answers = []
        for q in request.questions:
            value = values.pop(0)
            labels = {option.label for option in q.options}
            choices = tuple(item.strip() for item in value.replace("，", ",").split(",")) if q.multi_select else (value,)
            if set(choices) <= labels:
                answers.append(AskUserAnswer(header=q.header, selected=choices))
            else:
                answers.append(AskUserAnswer(header=q.header, custom_answer=value))
        calls[identity] = ask_user_result(request, AskUserResponse(answers=tuple(answers)))
    return DeferredToolResults(calls=calls)


@dataclass
class QqTask:
    root: Path
    text: str
    conversation: Conversation | None = None
    answers: DeferredToolResults | None = None
    recovery: bool = False
    group: CheckpointProvenance | None = None
    _recovery_token: str | None = field(default=None, init=False, repr=False)
    plan: InMemoryPlanStore = field(default_factory=InMemoryPlanStore, init=False, repr=False)

    @classmethod
    def for_chat(cls, bot, actor, text):
        key = hashlib.sha256(json.dumps([str(bot), str(actor)]).encode()).hexdigest()
        return cls((state_dir() / "harness-tasks") / key, text.strip())

    @classmethod
    def for_group(cls, bot, group_id, actor, text, checkpoint: CheckpointProvenance):
        identity = ["group", str(bot), str(group_id), str(actor)]
        key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
        return cls((state_dir() / "harness-tasks/groups") / key, text.strip(), group=checkpoint)

    @property
    def active(self):
        return self.root / "active"

    @property
    def pending(self):
        return self.root / "pending"

    def _save_question_sources(self, code: str, sources: GroupSources) -> None:
        # Delivery can finish after another turn has replaced or consumed this question.
        try:
            if (self.pending / "code").read_text() != code:
                return
            path = self.pending / "sources.json"
            prior = GroupSources.model_validate_json(path.read_bytes())
        except FileNotFoundError:
            return
        merged = GroupSources(trigger_id=min(prior.trigger_id, sources.trigger_id),
                              sequences=prior.sequences | sources.sequences)
        temporary = path.with_suffix(".tmp")
        temporary.write_bytes(merged.model_dump_json().encode())
        temporary.replace(path)

    async def _permitted(self, folder: Path) -> bool:
        if self.group is None:
            return True
        try:
            prior = GroupSources.model_validate_json((folder / "sources.json").read_bytes())
        except (FileNotFoundError, ValidationError):
            return False
        return await self.group.inherit(prior)

    def _question(self, questions, code):
        if self.group:
            self.group.bind_delivery(lambda sources: self._save_question_sources(code, sources))
        return _prompt(questions, code, group=self.group is not None)

    async def _discard(self, folder, *, required: bool = False):
        # Never let a cancelled background delete race a replacement at the same path.
        retired = self.root / uuid4().hex
        try:
            folder.rename(retired)
        except FileNotFoundError:
            if required:
                raise
            return
        await asyncio.to_thread(shutil.rmtree, retired)

    async def prepare(self):
        """Select under the private delivery or group execution lock."""
        # SQLite can create and unlink WAL sidecars on a read, refreshing the directory mtime.
        for folder, marker in ((self.active, "steps.db"), (self.pending, "code")):
            stamp = folder / marker
            if folder.exists() and (not stamp.exists() or time() - stamp.stat().st_mtime >= 86400):
                await self._discard(folder)
        if self.text == "取消继续":
            await self._discard(self.pending)
            await self._discard(self.active)
            return "已清除你在当前会话的待回答问题和恢复记录。"
        parts = self.text.split(maxsplit=2)
        if parts and parts[0] == "继续任务":
            return await self._answer(parts)
        if self.text == "恢复任务":
            return await self._recover()
        return None

    async def begin(self):
        """Create a fresh step store and consume any answer just before Agent.run."""
        if self.answers is not None:
            if self.conversation is None or (self.pending / "code").read_text() != self.conversation.conversation_id:
                raise RuntimeError("Question changed before continuation")
            await self._discard(self.pending, required=True)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        await self._discard(self.active)
        self.active.mkdir(mode=0o700)
        if self.group:
            (self.active / "sources.json").write_bytes(self.group.sources.model_dump_json().encode())

    async def _answer(self, parts):
        if not self.pending.exists():
            return _EXPIRED
        if not await self._permitted(self.pending):
            await self._discard(self.pending)
            return _EXPIRED
        code = (self.pending / "code").read_text()
        if len(parts) >= 2 and parts[1] != code:
            return "请使用问题中给出的继续任务编号。发送「继续任务」可重看问题。"
        database = self.pending / "questions.db"
        store = SqliteConversationStore(database=database)
        self.conversation = await store.load(code)
        if self.conversation is None:
            return _EXPIRED
        questions = _questions(self.conversation.deferred_tool_requests)
        if len(parts) < 3:
            # The original QQ delivery may have failed before the sender saw the code.
            return self._question(questions, code)
        try:
            self.answers = _answers(questions, parts[2])
        except ValueError:
            self.answers = None
        if self.answers is None:
            return self._question(questions, code)
        # begin() consumes the pending directory. Restore only this validated
        # question's items before claiming it, never for a normal chat or recovery.
        saved = SqlitePlanStore(database=str(database), session=code)
        await self.plan.set_items(await saved.get_items())
        return None

    async def _recover(self):
        if not (self.active / "steps.db").exists():
            return _EXPIRED
        # Revoke any older receipt before the first asynchronous read of this checkpoint.
        self._recovery_token = uuid4().hex
        (self.active / "recovery-token").write_text(self._recovery_token, encoding="ascii")
        if not await self._permitted(self.active):
            await self._discard(self.active)
            return _EXPIRED
        store = SqliteStepStore(database=self.active / "steps.db")
        if await store.list_unresolved_tool_effects(run_id="main"):
            return "上次操作的执行结果不明，已停止恢复。请先核对实际结果。"
        last = await store.latest_snapshot(run_id="main", include_interrupted=True)
        if not last or not last.messages or last.state != "complete" or not isinstance(last.messages[-1], ModelRequest):
            return _EXPIRED
        if not any(isinstance(p, ToolReturnPart) for p in last.messages[-1].parts):
            return _EXPIRED
        # Use the exact snapshot checked above, including any media the store already restored.
        self.conversation = Conversation(messages=last.messages)
        self.recovery = True
        return None

    def capabilities(self):
        store = _QqSteps(database=self.active / "steps.db", max_snapshots_per_run=2)
        return [StepPersistence(store, run_id="main"), AskUser(answerer=None)]

    async def clear_recovery(self):
        if not self.recovery or self._recovery_token is None:
            return
        # Claim the exact generation before yielding. Never enqueue deletion of the live path.
        try:
            if (self.active / "recovery-token").read_text(encoding="ascii") != self._recovery_token:
                return
        except FileNotFoundError:
            return
        await self._discard(self.active)

    async def run(self, agent, prompt, conversation, *, on_recovery=None, **kwargs):
        if self.conversation is not None:
            conversation = replace(self.conversation, messages=_resume_messages(self.conversation.messages))
            prompt = _RECOVER if self.recovery else None
        if not self.recovery:
            await self.begin()
        result = await agent.run(
            prompt, conversation=conversation, deferred_tool_results=self.answers,
            timeout=remaining_agent_time(), **kwargs,
        )
        if self.recovery:
            if isinstance(result.output, str) and result.output.strip():
                if on_recovery is not None:
                    on_recovery(self)
                else:
                    await self.clear_recovery()
            return None
        question = None
        if isinstance(result.output, DeferredToolRequests):
            questions = _questions(result.output)
            code = uuid4().hex[:12]
            # Revocable QQ history is never a second persistent chat transcript.
            live = _execution_messages(result.conversation.messages)
            paused = Conversation(messages=live, conversation_id=code, usage=result.conversation.usage,
                                  deferred_tool_requests=result.output)
            database = self.active / "questions.db"
            store = SqliteConversationStore(database=database)
            await store.save(paused)
            # Publish both stores together by renaming the active directory.
            saved = SqlitePlanStore(database=str(database), session=code)
            await saved.set_items(await self.plan.get_items())
            (self.active / "code").write_text(code)
            await self._discard(self.pending)
            self.active.rename(self.pending)
            # Repeated reads of the pending question must not extend its lifetime.
            (self.pending / "code").touch()
            question = self._question(questions, code)
        else:
            await self._discard(self.active)
        return question
