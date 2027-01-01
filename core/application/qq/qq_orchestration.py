"""One QQ turn after admission, independent of the transport and model SDKs."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from core.application.orchestration import ConversationOrchestrator, TurnOutcome, TurnStatus
from core.concurrency import agent_timeout
from core.contracts import (
    AgentCore,
    AgentResponse,
    ConversationRef,
    DeliveryPort,
    DeliveryReceipt,
    DeliveryStatus,
    HistoryStore,
)
from core.contracts.delivery import DeliveryResult
from core.contracts.message_envelope import serialize_agent_payload

from .qq_request import QqRequest, eligible, inbound_message, turn_trigger

if TYPE_CHECKING:
    from core.contracts.sessions import ConversationStore, QqTurnContext

logger = logging.getLogger(__name__)

type History = list[dict[str, Any]]
type SendText = Callable[[int | None, int | None, str], Awaitable[DeliveryResult]]
type PendingWarning = tuple[str, Callable[[], Awaitable[None]]]


class TurnSession(AgentCore, DeliveryPort, Protocol):
    """An execution scope that can send only its own answer, once."""

    @property
    def should_notify_quota(self) -> bool: ...

    async def close(self) -> None: ...


class OpenSession(Protocol):
    def __call__(
        self, context: QqRequest, target: ConversationRef, core: AgentCore, delivery: DeliveryPort, /, *,
        database: ConversationStore,
    ) -> TurnSession: ...


@dataclass(slots=True)
class _TurnDelivery:
    """Guard the transport and settle a turn without a delivered history row."""

    service: QqTurnService
    context: QqRequest
    trigger_id: int | None
    delegate: DeliveryPort

    async def send(self, target: ConversationRef, response: AgentResponse) -> DeliveryReceipt:
        if not response.text.strip() and not response.artifacts:
            return DeliveryReceipt(DeliveryStatus.FAILED, errors=("empty_response",))
        if not await self.service.may_continue(self.context):
            return DeliveryReceipt(DeliveryStatus.FAILED, errors=("cancelled",))
        if self.trigger_id is not None:
            await self.service.database().qq_sessions.begin_delivery(self.trigger_id)
        self.context.delivery_started = True
        return await self.delegate.send(target, response)

    async def settle(self, outcome: TurnOutcome) -> None:
        if self.trigger_id is None:
            return
        sessions = self.service.database().qq_sessions
        if outcome.status in {TurnStatus.SILENT, TurnStatus.GATED}:
            await sessions.silent(self.trigger_id)
        elif self.context.delivery_started and outcome.receipt is not None and not outcome.receipt.delivered_text:
            await sessions.finish_without_text(
                self.trigger_id, outcome.receipt.status.value, time.time_ns() // 1_000_000,
            )


@dataclass(frozen=True, slots=True)
class QqTurnService:
    """Stateless application service. Per-turn state belongs to the request and session."""

    database: Callable[[], ConversationStore]
    send_text: SendText
    open_session: OpenSession
    claim_warning: Callable[[str], Awaitable[PendingWarning | None]]

    async def prepare(self, context: QqRequest, previous_reply_payload, original_text: str) -> None:
        finalize_message_context = getattr(self.database(), "finalize_message_context", None)
        if callable(finalize_message_context) and context.reply_to != previous_reply_payload:
            try:
                await finalize_message_context(
                    time=context.msg_time,
                    **context.message_identity,
                    reply_context_json=(serialize_agent_payload(context.reply_to) if context.reply_to else None),
                )
            except Exception as exc:
                logger.warning("消息上下文定稿失败（不影响回复）: %s: %s", type(exc).__name__, exc)

        from core.contracts.ens_gate import _ens_prefix

        cleaned = original_text.strip().lstrip("/")
        if cleaned[:3].lower() == "vep":
            _ens_prefix.set("vep")
        elif cleaned[:2].lower() == "ve":
            _ens_prefix.set("ve")
        else:
            _ens_prefix.set("")

        if context.group_channel:
            context.group_channel.attach(context.admission)

    async def queue(
        self,
        context: QqRequest,
        operation: Callable[[], Awaitable[bool]],
        *,
        reaction: Callable[[bool], Awaitable[None]],
        serialize: Callable,
        job_timeout: float,
        private_queue_timeout: float | None,
    ) -> None:
        if not context.admitted:
            return
        started = False
        group_id = context.group_id
        reaction_started = False
        queue_timeout = (private_queue_timeout or job_timeout) if group_id is None else job_timeout

        async def process() -> bool:
            nonlocal started, reaction_started
            # Only after admission AND the delivery lock belong to us can a private
            # turn start consuming its execution budget. Group scheduling is unchanged.
            if group_id is None:
                now = asyncio.get_running_loop().time()
                if (end := deadline.when()) is not None and now >= end:
                    raise TimeoutError
                deadline.reschedule(now + job_timeout)
            started = True
            if group_id is not None and eligible(context):
                reaction_started = True
                await reaction(True)
            return await operation()

        try:
            try:
                delivery_key = f"delivery:{context.workspace_key}"
                async with agent_timeout(queue_timeout) as deadline:
                    if context.admission is not None:
                        await context.admission.wait()
                    if context.group_channel is not None and context.group_channel.decision is not None:
                        context.group_delivery_key = delivery_key
                        await context.group_channel.run_queued(process)
                    else:
                        await serialize(delivery_key, process)
            finally:
                if group_id is not None and reaction_started:
                    await reaction(False)
        except TimeoutError:
            phase = "delivery" if context.delivery_started else "execution" if started else "queue"
            logger.warning(
                "会话回复超时 group_id=%s user_id=%s phase=%s limit_s=%s",
                group_id, context.user_id, phase, job_timeout if started else queue_timeout,
            )
            await self._notify_timeout(context, started)

    async def process(
        self, context: QqRequest, history_messages: History | None, *,
        history_limit: int, run: Callable[[QqRequest, History, QqTurnContext | None], Awaitable[bool]],
    ) -> bool:
        if not await self.may_continue(context):
            return False
        if not eligible(context):
            logger.info("忽略没有文本、引用或直接提及的 QQ 消息: event_id=%s", context.event_id)
            return False
        if context.admission is not None:
            context.admission.running = True
        turn = None
        if context.admission is not None and context.message_id is not None:
            messages_db = self.database()
            try:
                turn = await messages_db.qq_sessions.start(
                    context.admission.key, context.message_id, context.msg_time, turn_trigger(context),
                    limit=history_limit,
                )
            except Exception as exc:
                logger.warning("QQ 会话历史准备失败: %s", type(exc).__name__)
                return await self.notice(context, "本轮上下文准备失败，请稍后重试。")
            sequences = turn.source_sequences | context.admission.sources
            if turn.hide_quote:
                context.reply_to = None
                context.reply_seq = None
                context.quoted_images = []
            if quote := (context.reply_to or {}).get("message_id"):
                sequences = sequences | {str(quote)}
            context.admission.sources = sequences
            key = context.admission.key
            if key.group_id is not None and sequences and await messages_db.qq_lifecycle.recalled(key.bot_id, key.group_id, sequences):
                return False
        return await run(context, list(history_messages or []), turn)

    async def run(
        self, context: QqRequest, turn: QqTurnContext | None, *,
        core: AgentCore, history: HistoryStore, delivery: DeliveryPort,
        history_limit: int,
    ) -> bool:
        if not context.admitted:
            return False
        message = inbound_message(context, turn)
        trigger_id = context.message_id if turn is not None else None
        guarded = _TurnDelivery(self, context, trigger_id, delivery)
        session = self.open_session(context, message.conversation, core, guarded, database=self.database())
        try:
            outcome = await ConversationOrchestrator(session, history_limit=history_limit).handle(
                message,
                policy=context.gate,
                history=history,
                delivery=session,
                workspace_key=context.workspace_key,
                capabilities=frozenset({"platform:qq", "qq:tools"}),
                execution_profile="qq",
                allow_silent_reply=context.allow_silent_reply,
            )
            await guarded.settle(outcome)
            if outcome.status == TurnStatus.DELIVERED and session.should_notify_quota:
                await self._notify_low_quota(context)
        finally:
            await session.close()
        if outcome.status in {TurnStatus.DELIVERED, TurnStatus.HISTORY_APPEND_FAILED}:
            if outcome.status == TurnStatus.HISTORY_APPEND_FAILED:
                logger.warning("QQ 回复已送达但历史写入失败: trigger_id=%s", trigger_id)
            return outcome.receipt is not None and outcome.receipt.status == DeliveryStatus.DELIVERED
        if outcome.status in {TurnStatus.SILENT, TurnStatus.GATED}:
            return False
        if outcome.status in {TurnStatus.HISTORY_FAILED, TurnStatus.GATE_FAILED}:
            logger.warning("QQ 中立路径前置阶段失败: %s", outcome.error or outcome.status)
            return await self.notice(context, "本轮上下文准备失败，请稍后重试。")
        if outcome.status == TurnStatus.AGENT_FAILED:
            notice = (
                outcome.response.text.strip()
                if outcome.response is not None and outcome.response.text.strip()
                else "本轮处理失败，请稍后重试。"
            )
            return await self.notice(context, notice)
        logger.warning(
            "QQ 中立路径投递失败: %s %s", outcome.error or outcome.status,
            outcome.receipt.errors if outcome.receipt is not None else (),
        )
        return False

    async def may_continue(self, context: QqRequest) -> bool:
        if not context.admitted:
            return False
        if context.admission is None or context.group_id is None or context.message_id is None:
            return True
        key = context.admission.key
        store = getattr(self.database(), "qq_lifecycle", None)
        if store is None:
            return True
        if not await store.permits(key.bot_id, context.group_id, key.user_id, context.message_id, context.event_id):
            return False
        sources = context.admission.sources
        return not sources or not await store.recalled(key.bot_id, context.group_id, sources)

    async def reply_id(self, context: QqRequest) -> int | None:
        """Reuse the delayed-group reply heuristic for neutral sends."""

        if context.group_id is None or time.time() * 1000 - context.msg_time < 10_000:
            return None
        count_intervening = getattr(self.database(), "count_intervening_group_messages", None)
        if not callable(count_intervening):
            return None
        intervening_messages = await count_intervening(
            group_id=context.group_id,
            bot_user_id=int(context.source.bot_id),
            user_id=int(context.user_id),
            after_time=context.msg_time,
            after_message_id=context.message_id,
        )
        return context.event_id if intervening_messages >= 5 else None

    async def notice(self, context: QqRequest, text: str) -> bool:
        """Send one bounded neutral-path failure notice without rerunning the Agent."""

        try:
            if not await self.may_continue(context):
                return False
            reply_id = await self.reply_id(context)
            delivery = await context.deliver(
                lambda: self.send_text(context.group_id, reply_id, text)
            )
        except Exception as exc:
            logger.warning("QQ 中立路径错误提示发送失败: %s", type(exc).__name__)
            return False
        return delivery.sent > 0

    async def _notify_low_quota(self, context: QqRequest) -> None:
        """A separate notice never changes the final answer or its history."""

        async def notify():
            if not await self.may_continue(context):
                return
            if warning := await self.claim_warning(context.user_id):
                text, release = warning
                reply_id = context.event_id if context.group_id is not None else None
                result = await self.send_text(context.group_id, reply_id, text)
                if not result.sent and not result.uncertain:
                    await release()

        try:
            await context.deliver(notify)
        except Exception as exc:
            # Never replay an uncertain send, or turn a confirmed answer into a failure.
            logger.warning("QQ 周额度提醒失败: %s", type(exc).__name__)

    async def _notify_timeout(self, context: QqRequest, started: bool) -> None:
        if context.delivery_started or not await self.may_continue(context):
            return
        notice = "本轮处理超时，请稍后重试。" if started else "等待处理超时，本轮请求尚未开始，请稍后重试。"
        try:
            async with asyncio.timeout(15):
                delivery = await context.deliver(
                    lambda: self.send_text(context.group_id, context.event_id, notice)
                )
                if delivery.errors:
                    logger.warning("会话超时提示未送达: %s", delivery.errors)
        except Exception as exc:
            logger.warning("会话超时提示发送失败: %s", type(exc).__name__)
