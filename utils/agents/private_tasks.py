"""Explicit continuation for one authenticated, serialized QQ private chat.

Harness owns the SQLite schemas. Keep the stores outside model-visible mounts.
No scheduled job, group message or quoted text may select a private checkpoint.
"""

import asyncio
import hashlib
import json
import shutil
from dataclasses import dataclass, replace
from pathlib import Path
from time import time
from uuid import uuid4

from pydantic_ai import Conversation, DeferredToolRequests, DeferredToolResults
from pydantic_ai.messages import ModelRequest, ToolReturnPart
from pydantic_ai_harness import AskUser, StepPersistence
from pydantic_ai_harness.ask_user import TOOL_NAME, AskUserAnswer, AskUserRequest, AskUserResponse, ask_user_result
from pydantic_ai_harness.conversation_store import SqliteConversationStore
from pydantic_ai_harness.step_persistence import SqliteStepStore, continue_run

from .pydantic_tools import LocalResult
from .session_context import split_history

_EXPIRED = "没有可继续的私聊任务，或任务已过期。"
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


class _PrivateSteps(SqliteStepStore):
    async def save_snapshot(self, snapshot):
        await super().save_snapshot(replace(snapshot, messages=_execution_messages(snapshot.messages)))


def _questions(requests):
    if not requests or requests.approvals or not requests.calls or any(c.tool_name != TOOL_NAME for c in requests.calls):
        raise ValueError("Expected only deferred questions")
    return [(call.tool_call_id, AskUserRequest.from_tool_call(call)) for call in requests.calls]


def _prompt(questions, code):
    lines = ["模型需要你补充信息。请勿提供密码或验证码。"]
    for _, request in questions:
        for q in request.questions:
            labels = " / ".join(option.label for option in q.options)
            lines.append(f"{q.question}（{labels}）")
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
class PrivateTask:
    root: Path
    text: str
    conversation: Conversation | None = None
    answers: DeferredToolResults | None = None
    recovery: bool = False

    @classmethod
    def for_chat(cls, bot, actor, text):
        key = hashlib.sha256(json.dumps([str(bot), str(actor)]).encode()).hexdigest()
        return cls(Path("cache/harness-tasks") / key, text.strip())

    @property
    def active(self):
        return self.root / "active"

    @property
    def pending(self):
        return self.root / "pending"

    async def _discard(self, folder):
        if folder.exists():
            await asyncio.to_thread(shutil.rmtree, folder)

    async def prepare(self):
        """The private delivery lock covers selection, consumption, execution and settlement."""
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        for folder in (self.active, self.pending):
            stamp = folder / "code" if folder == self.pending else folder
            if folder.exists() and (not stamp.exists() or time() - stamp.stat().st_mtime > 86400):
                await self._discard(folder)
        if self.text == "取消继续":
            await self._discard(self.pending)
            await self._discard(self.active)
            return "已清除本私聊的待回答问题和恢复记录。"
        parts = self.text.split(maxsplit=2)
        if parts and parts[0] == "继续任务":
            if notice := await self._answer(parts):
                return notice
        elif self.text == "恢复任务":
            if notice := await self._recover():
                return notice
        await self._discard(self.active)
        self.active.mkdir(mode=0o700)
        return None

    async def _answer(self, parts):
        if not self.pending.exists():
            return _EXPIRED
        code = (self.pending / "code").read_text()
        if len(parts) < 2 or parts[1] != code:
            return "请使用问题中给出的继续任务编号。"
        store = SqliteConversationStore(database=self.pending / "questions.db")
        self.conversation = await store.load(code)
        if self.conversation is None:
            return _EXPIRED
        questions = _questions(self.conversation.deferred_tool_requests)
        try:
            self.answers = _answers(questions, parts[2] if len(parts) == 3 else "")
        except ValueError:
            self.answers = None
        if self.answers is None:
            return _prompt(questions, code)
        # Claim the question before any new dispatch, even if a later request fails.
        claimed = self.root / uuid4().hex
        self.pending.rename(claimed)
        await self._discard(claimed)
        return None

    async def _recover(self):
        if not (self.active / "steps.db").exists():
            return _EXPIRED
        store = SqliteStepStore(database=self.active / "steps.db")
        if await store.list_unresolved_tool_effects(run_id="main"):
            return "上次操作的执行结果不明，已停止恢复。请先核对实际结果。"
        last = await store.latest_snapshot(run_id="main", include_interrupted=True)
        if not last or not last.messages or last.state != "complete" or not isinstance(last.messages[-1], ModelRequest):
            return _EXPIRED
        if not any(isinstance(p, ToolReturnPart) for p in last.messages[-1].parts):
            return _EXPIRED
        self.conversation = Conversation(messages=await continue_run(store, run_id="main"))
        self.recovery = True
        return None

    def capabilities(self):
        store = _PrivateSteps(database=self.active / "steps.db", max_snapshots_per_run=2)
        return [StepPersistence(store, run_id="main"), AskUser(answerer=None)]

    async def run(self, agent, prompt, conversation, **kwargs):
        if self.conversation is not None:
            conversation = self.conversation
            prompt = _RECOVER if self.recovery else None
        result = await agent.run(prompt, conversation=conversation, deferred_tool_results=self.answers, **kwargs)
        question = None
        if isinstance(result.output, DeferredToolRequests):
            questions = _questions(result.output)
            code = uuid4().hex[:12]
            # Revocable QQ history is never a second persistent chat transcript.
            live = _execution_messages(result.conversation.messages)
            paused = Conversation(messages=live, conversation_id=code, usage=result.conversation.usage,
                                  deferred_tool_requests=result.output)
            store = SqliteConversationStore(database=self.active / "questions.db")
            await store.save(paused)
            (self.active / "code").write_text(code)
            await self._discard(self.pending)
            self.active.rename(self.pending)
            # Repeated reads of the pending question must not extend its lifetime.
            (self.pending / "code").touch()
            question = _prompt(questions, code)
        else:
            await self._discard(self.active)
        return question
