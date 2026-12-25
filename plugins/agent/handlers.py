# ruff: noqa: E402

import asyncio
import os
import re
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nonebot import get_driver, logger, on_message, on_notice
from nonebot.adapters.milky.bot import Bot
from nonebot.adapters.milky.event import (
    GroupDisbandEvent,
    GroupMemberDecreaseEvent,
    GroupMemberIncreaseEvent,
    MessageEvent,
    MessageRecallEvent,
)
from nonebot_plugin_apscheduler import scheduler

from utils.agent_orchestration import ConversationOrchestrator, TurnOutcome, TurnStatus
from utils.agent_protocol import (
    AgentRequest,
    AgentResponse,
    ConversationRef,
    DeliveryReceipt,
    DeliveryStatus,
    GateDecision,
    MessageRef,
)
from utils.agents import (
    ChatEngine,
    conversation_workspace_key,
    run_serialized,
)
from utils.agents.message_envelope import (
    EMPTY_MESSAGE_CONTEXT_MARKER,
    build_agent_attachment_payload,
    serialize_agent_payload,
)
from utils.agents.message_envelope import content_for_persisted_images as _remove_attached_image_placeholders
from utils.agents.neutral_core import HyperBotCore
from utils.agents.runtime_gateway import HyperBotRuntime
from utils.agents.transcript import reply as agent_reply
from utils.configs import EnvConfig
from utils.database import MessageDatabase, get_engine
from utils.database.engine import _run_database
from utils.database.qq_sessions import QqSessionKey, QqTurnContext
from utils.database.schema import platform_message_key
from utils.media import resolve_media
from utils.message import (
    download_media,
    message_check,  # noqa: F401  # deprecated compatibility export; provider-side safety is authoritative
    message_extract,
    outgoing_message_content,  # noqa: F401  # re-exported: tests and callers read it from this module
    sanitize_outgoing_text,
    send_messages,
)
from utils.speech_recognition import transcribe_message_audio
from utils.timeutil import add_daily_job

from . import storage
from .adapters import (
    QqDelivery,
    QqHistoryStore,
    QqMessageAdapter,
    QqReplyPolicy,
    QqToolProvider,
)
from .attachments import PendingAttachments, cleanup_staged_message_files, extract_message_files, stage_message_files
from .document_parsing import parse_staged_files
from .gateway import is_bare_call, message_gateway
from .message_normalizer import NORMALIZED_VERSION, normalize_segments, segments_to_raw_json
from .monitoring import start_monitoring, stop_monitoring
from .reply_context import (
    build_reply_context,
    hydrate_recent_media_context,
    reply_seq_from_segments,
    requests_recent_media,
    segments_directly_mention_user,
    sender_names_from_milky_message,
)
from .session_admission import QQ_REQUEST_CANCELLED, QqAdmission, cancel_group_work, find_pending, reserve

if TYPE_CHECKING:
    from utils.message import MediaItem

    from .attachments import MessageFileItem, StagedMessageFile
    from .message_normalizer import NormalizedMessage


async def _is_session_notice(event) -> bool:
    return isinstance(event, (GroupDisbandEvent, GroupMemberDecreaseEvent, GroupMemberIncreaseEvent, MessageRecallEvent))


session_notice = on_notice(rule=_is_session_notice, priority=10, block=False)


@session_notice.handle()
async def handle_session_notice(
    event: GroupDisbandEvent | GroupMemberDecreaseEvent | GroupMemberIncreaseEvent | MessageRecallEvent,
):
    messages_db = storage.get_database()
    bot_id = int(event.self_id)
    if isinstance(event, MessageRecallEvent):
        if event.data.message_scene == "group":
            await messages_db.qq_lifecycle.recall(bot_id, event.data.peer_id, event.data.message_seq)
            cancel_group_work(bot_id, event.data.peer_id, sequence=event.data.message_seq)
            from .group_channel import withdraw
            await withdraw(bot_id, event.data.peer_id, message_id=str(event.data.message_seq))
        return
    group_id = event.data.group_id
    user_id = bot_id if isinstance(event, GroupDisbandEvent) else event.data.user_id
    active = isinstance(event, GroupMemberIncreaseEvent)

    async def apply_notice():
        whole_group = user_id == bot_id
        changed = await messages_db.qq_lifecycle.membership(bot_id, group_id, 0 if whole_group else user_id, event.time, active=active)
        if changed and not active:
            cancel_group_work(bot_id, group_id, user_id=None if whole_group else user_id)
            from .group_channel import withdraw
            await withdraw(bot_id, group_id, actor=None if whole_group else str(user_id), disband=whole_group)

    await run_serialized(f"qq-membership:{bot_id}:{group_id}", apply_notice)


chat_engine = ChatEngine()
driver = get_driver()

common = on_message(priority=10)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
CACHE_CLEANUP_JOB_ID = "hyperbot_daily_cache_cleanup"
_CANCEL_COMMAND = re.compile(r"^/cancel(?:\s+(\d{1,19}))?$", re.IGNORECASE)


@dataclass(slots=True)
class AgentRequestContext:
    event: MessageEvent
    user_id: str
    user_name: str
    event_id: int
    group_id: int | None
    msg_time: int
    text: str
    quoted_images: list[bytes]
    images: list[bytes]
    videos: list[bytes]
    audio: list[bytes] = field(default_factory=list)
    recent_images: list[bytes] = field(default_factory=list)
    attachments: list[dict[str, object]] = field(default_factory=list)
    current_attachments: list[dict[str, object]] = field(default_factory=list)
    recent_attachments: list[dict[str, object]] = field(default_factory=list)
    user_nickname: str | None = None
    user_card: str | None = None
    reply_to: dict[str, object] | None = None
    reply_seq: int | None = None
    direct_mention: bool = False
    call_only: bool = False
    message_id: int | None = None
    admission: QqAdmission | None = None
    delivery_started: bool = False
    group_channel: Any = None
    topic_delivery_key: str | None = None
    private_deadline: asyncio.Timeout | None = field(default=None, repr=False)

    async def deliver(self, operation):
        # Private and unrouted turns already hold the full delivery lock.
        if self.topic_delivery_key is None:
            return await operation()
        return await run_serialized(self.topic_delivery_key, operation)

    @property
    def message_identity(self) -> dict[str, int]:
        return {"message_id": self.message_id} if self.message_id is not None else {}


def _agent_workspace_key(user_id: str, group_id: int | None) -> str:
    return conversation_workspace_key(user_id, group_id)


def _qq_reply_ref(context: AgentRequestContext, conversation: ConversationRef) -> MessageRef | None:
    """Build an opaque reply reference without exposing the legacy payload."""

    message_id = None
    if isinstance(context.reply_to, dict):
        message_id = context.reply_to.get("message_id")
    if message_id is None:
        message_id = context.reply_seq
    if message_id is None:
        return None
    return MessageRef(platform="qq", conversation=conversation, message_id=str(message_id))


def _agent_memory_dir(user_id: str, group_id: int | None) -> Path:
    working_dir = Path(getattr(chat_engine, "working_dir", os.path.join(os.getcwd(), "cache", "sandbox")))
    return working_dir / "memory" / _agent_workspace_key(user_id, group_id)


async def _collect_incoming_assets(
    media_coro,
    files_coro,
    quote_coro=None,
):
    coroutines = [media_coro, files_coro]
    if quote_coro is not None:
        coroutines.append(quote_coro)
    tasks = [asyncio.ensure_future(coroutine) for coroutine in coroutines]
    try:
        results = await asyncio.gather(*tasks, return_exceptions=True)
    except BaseException:
        for task in tasks:
            task.cancel()
        settled = await asyncio.gather(*tasks, return_exceptions=True)
        cleanup_staged_message_files(settled[1] if isinstance(settled[1], list) else [])
        raise
    staged_files = results[1] if isinstance(results[1], list) else []
    if phase_error := next((result for result in results if isinstance(result, BaseException)), None):
        cleanup_staged_message_files(staged_files)
        raise phase_error
    quote_result = results[2] if quote_coro is not None else (None, [])
    return results[0], staged_files, quote_result


def _group_member_role(event: MessageEvent) -> str | None:
    member = getattr(getattr(event, "data", None), "group_member", None)
    role = getattr(member, "role", None)
    if role in (None, ""):
        return None
    return str(role)


def _allows_silent_reply(context: AgentRequestContext) -> bool:
    """Only opportunistic, non-addressed group turns may end silently."""
    if context.group_id is None or context.direct_mention or context.call_only:
        return False
    is_tome = getattr(context.event, "is_tome", None)
    return not bool(is_tome()) if callable(is_tome) else True


def _remove_structured_reply_marker(text: str, reply_seq: int | None) -> str:
    """Drop the legacy text marker once reply identity is carried structurally."""
    if reply_seq is None or not text:
        return text
    marker = f"[回复消息:{reply_seq}]"
    return text.removeprefix(marker).strip()


def _with_media_placeholders(text, audio_downloaders, video_downloaders) -> str:
    if video_downloaders and "[视频" not in text:
        text += "\n" + " ".join("[视频]" for _ in video_downloaders)
    if audio_downloaders and "[语音" not in text:
        text += "\n" + " ".join("[语音]" for _ in audio_downloaders)
    return text.strip()


async def _cancel_qq_request(key: QqSessionKey, sequence: int | None) -> None:
    if sequence is None:
        await common.finish("请引用你的触发消息发送 /cancel，或使用 /cancel <消息序号>。")
    pending = find_pending(key, sequence)
    if pending is None:
        await common.finish("这条消息没有可取消的本人请求。")
    platform_key = platform_message_key(msg_id=sequence, user_id=key.user_id, group_id=key.group_id, bot_user_id=key.bot_id)
    if platform_key is None:
        await common.finish("无法确认请求所属会话。")
    await storage.get_database().qq_lifecycle.cancel_ingress(platform_key)
    pending.cancel()
    await common.finish("已请求停止处理这条消息。")


def _read_cancel_command(segments):
    if any(segment.get("type") not in {"reply", "mention", "text"} for segment in segments):
        return None
    text = "".join(str(segment.get("data", {}).get("text", "")) for segment in segments if segment.get("type") == "text")
    return _CANCEL_COMMAND.fullmatch(text.strip())


async def _close_qq_turn(trigger_id: int, enqueue: asyncio.Task[bool]) -> None:
    try:
        if await asyncio.shield(enqueue):
            await storage.get_database().qq_sessions.interrupt(trigger_id)
    except Exception as exc:
        logger.warning("会话状态结算失败: {}", type(exc).__name__)


async def _may_continue(context: AgentRequestContext) -> bool:
    if context.admission is None:
        return True
    if context.admission.cancelled:
        return False
    if context.group_id is None or context.message_id is None:
        return True
    key = context.admission.key
    store = getattr(storage.get_database(), "qq_lifecycle", None)
    if store is None:
        return True
    if not await store.permits(key.bot_id, context.group_id, key.user_id, context.message_id, context.event_id):
        return False
    sources = context.admission.sources
    return not sources or not await store.recalled(key.bot_id, context.group_id, sources)


def _model_text(context: AgentRequestContext) -> str:
    if context.call_only:
        return EMPTY_MESSAGE_CONTEXT_MARKER
    if context.text or not context.direct_mention:
        return context.text
    if context.images or context.audio or context.videos or context.attachments or context.reply_to or context.reply_seq:
        return context.text
    return EMPTY_MESSAGE_CONTEXT_MARKER


def _qq_neutral_eligible(context: AgentRequestContext) -> bool:
    """Return whether the normalized QQ event contains an Agent turn.

    The reply gateway has already authorized the turn. Persisting an image can
    remove its text placeholder, so media and attachment payloads must also
    count as input here.
    """

    return bool(
        context.text.strip()
        or context.reply_seq is not None
        or context.reply_to
        or context.direct_mention
        or context.images
        or context.quoted_images
        or context.recent_images
        or context.audio
        or context.videos
        or context.attachments
        or context.current_attachments
        or context.recent_attachments
    )


class _QqNeutralCore:
    """Sanitize the neutral response before the QQ delivery port sends it."""

    def __init__(self, core: HyperBotCore) -> None:
        self._core = core

    async def run(self, request: AgentRequest, *, tools=(), progress_reporter=None) -> AgentResponse:
        if progress_reporter is None:
            response = await self._core.run(request, tools=tools)
        else:
            response = await self._core.run(request, tools=tools, progress_reporter=progress_reporter)
        sanitized = await sanitize_outgoing_text(response.text)
        sanitized_text = sanitized or ""
        if sanitized_text == response.text:
            return response
        return replace(response, text=sanitized_text)


class _QqNeutralDelivery(QqDelivery):
    """Reject empty turns before they reach the QQ delivery port."""

    def __init__(self, *, context: AgentRequestContext, trigger_id: int | None, text_sender):
        super().__init__(text_sender=text_sender)
        self.context = context
        self.trigger_id = trigger_id

    async def send(self, target: ConversationRef, response: AgentResponse) -> DeliveryReceipt:
        if not response.text.strip() and not response.artifacts:
            return DeliveryReceipt(DeliveryStatus.FAILED, errors=("empty_response",))
        if not await _may_continue(self.context):
            return DeliveryReceipt(DeliveryStatus.FAILED, errors=("cancelled",))
        if self.trigger_id is not None:
            await storage.get_database().qq_sessions.begin_delivery(self.trigger_id)
        self.context.delivery_started = True
        return await super().send(target, response)

    async def settle(self, outcome: TurnOutcome) -> None:
        if self.trigger_id is None:
            return
        messages_db = storage.get_database()
        if outcome.status in {TurnStatus.SILENT, TurnStatus.GATED}:
            await messages_db.qq_sessions.silent(self.trigger_id)
        elif self.context.delivery_started and outcome.receipt is not None and not outcome.receipt.delivered_text:
            await messages_db.qq_sessions.finish_without_text(
                self.trigger_id, outcome.receipt.status.value, time.time_ns() // 1_000_000,
            )


async def _qq_reply_id_for_context(context: AgentRequestContext) -> int | None:
    """Reuse the delayed-group reply heuristic for neutral sends."""

    if context.group_id is None or time.time() * 1000 - context.msg_time < 10_000:
        return None
    count_intervening = getattr(storage.get_database(), "count_intervening_group_messages", None)
    if not callable(count_intervening):
        return None
    intervening_messages = await count_intervening(
        group_id=context.group_id,
        bot_user_id=int(context.event.self_id),
        user_id=int(context.user_id),
        after_time=context.msg_time,
        after_message_id=context.message_id,
    )
    return context.event_id if intervening_messages >= 5 else None


async def _send_qq_neutral_notice(context: AgentRequestContext, text: str) -> bool:
    """Send one bounded neutral-path failure notice without rerunning the Agent."""

    try:
        if not await _may_continue(context):
            return False
        reply_id = await _qq_reply_id_for_context(context)
        delivery = await context.deliver(
            lambda: send_messages(context.group_id, reply_id, {"messages": [agent_reply(text)]})
        )
    except Exception as exc:
        logger.warning("QQ 中立路径错误提示发送失败: {}", type(exc).__name__)
        return False
    return delivery.sent > 0


async def _run_qq_neutral(
    context: AgentRequestContext,
    history_messages: list[dict[str, Any]],
    turn: QqTurnContext | None = None,
) -> bool:
    """Run one QQ turn through the platform-neutral application boundary.

    Returns whether the turn is considered handled.  Every path goes through
    the neutral boundary, so the legacy Agent is never retried afterwards.
    """

    adapter = QqMessageAdapter(getattr(context.event, "self_id", ""))
    conversation = adapter.conversation(group_id=context.group_id, user_id=context.user_id)
    trigger_id = context.message_id if turn is not None else None
    metadata = None if turn is None else {
        "qq_trigger_id": trigger_id,
        "qq_session_context": {
            "own_messages": turn.own_messages,
            "group_background": turn.group_background,
            "replies_delivered_after_trigger": turn.later_replies,
        },
    }
    message = adapter.text_message(
        message_id=context.event_id,
        group_id=context.group_id,
        user_id=context.user_id,
        user_name=context.user_name,
        text=_model_text(context),
        created_at=datetime.fromtimestamp(context.msg_time / 1000, tz=UTC),
        role=_group_member_role(context.event),
        mentions_agent=context.direct_mention,
        images=context.images,
        audio=context.audio,
        videos=context.videos,
        attachments=context.current_attachments or context.attachments,
        recent_images=context.recent_images,
        recent_attachments=context.recent_attachments,
        reply_to=_qq_reply_ref(context, conversation),
        quoted_payload=context.reply_to,
        quoted_images=context.quoted_images,
        metadata=metadata,
    )

    async def load_history(_query):
        return turn.history if turn is not None else history_messages

    async def allow_gateway_result(_message, _history):
        return GateDecision(True, reason="legacy_gateway_passed")

    async def send_text(_target: ConversationRef, text: str):
        reply_id = await _qq_reply_id_for_context(context)
        return await send_messages(
            context.group_id,
            reply_id,
            {"messages": [agent_reply(text)]},
        )

    delivery = _QqNeutralDelivery(context=context, trigger_id=trigger_id, text_sender=send_text)
    core = _QqNeutralCore(HyperBotCore(HyperBotRuntime(cognitive=chat_engine)))
    async with AsyncExitStack() as scope:
        from .qq_conversation import conversation_for

        session = conversation_for(context, conversation, core, delivery)
        scope.push_async_callback(session.close)
        outcome = await ConversationOrchestrator(
            session,
            history_limit=EnvConfig.QUERY_MESSAGE_NUMBERS,
        ).handle(
            message,
            policy=QqReplyPolicy(allow_gateway_result),
            history=QqHistoryStore(database=storage.get_database(), loader=load_history, session_trigger_id=trigger_id),
            delivery=session,
            tools=QqToolProvider(),
            workspace_key=_agent_workspace_key(context.user_id, context.group_id),
            capabilities=frozenset({"platform:qq", "qq:tools"}),
            allow_silent_reply=_allows_silent_reply(context),
        )
        await delivery.settle(outcome)
    if outcome.status in {TurnStatus.DELIVERED, TurnStatus.HISTORY_APPEND_FAILED}:
        if outcome.status == TurnStatus.HISTORY_APPEND_FAILED:
            logger.warning("QQ 回复已送达但历史写入失败: trigger_id={}", trigger_id)
        return outcome.receipt is not None and outcome.receipt.status == DeliveryStatus.DELIVERED
    if outcome.status in {TurnStatus.SILENT, TurnStatus.GATED}:
        return False
    if outcome.status in {TurnStatus.HISTORY_FAILED, TurnStatus.GATE_FAILED}:
        logger.warning("QQ 中立路径前置阶段失败: {}", outcome.error or outcome.status)
        return await _send_qq_neutral_notice(context, "本轮上下文准备失败，请稍后重试。")
    if outcome.status == TurnStatus.AGENT_FAILED:
        notice = (
            outcome.response.text.strip()
            if outcome.response is not None and outcome.response.text.strip()
            else "本轮处理失败，请稍后重试。"
        )
        return await _send_qq_neutral_notice(context, notice)
    logger.warning(
        "QQ 中立路径投递失败: {} {}", outcome.error or outcome.status,
        outcome.receipt.errors if outcome.receipt is not None else (),
    )
    return False


async def _process_agent_request(
    context: AgentRequestContext,
    history_messages: list[dict[str, Any]] | None = None,
) -> bool:
    if not await _may_continue(context):
        return False
    if not _qq_neutral_eligible(context):
        logger.info("忽略没有文本、引用或直接提及的 QQ 消息: event_id={}", context.event_id)
        return False
    if context.admission is not None:
        context.admission.running = True
    turn = None
    if context.admission is not None and context.message_id is not None:
        messages_db = storage.get_database()
        try:
            turn = await messages_db.qq_sessions.start(
                context.admission.key, context.message_id, context.msg_time, _turn_trigger(context),
                limit=EnvConfig.QUERY_MESSAGE_NUMBERS,
            )
        except Exception as exc:
            logger.warning("QQ 会话历史准备失败: {}", type(exc).__name__)
            return await _send_qq_neutral_notice(context, "本轮上下文准备失败，请稍后重试。")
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
    return await _run_qq_neutral(context, list(history_messages or []), turn)


def _turn_trigger(context: AgentRequestContext) -> dict[str, object]:
    trigger = {
        "message_id": str(context.event_id),
        "time_ms": context.msg_time,
        "sender": {"user_id": context.user_id, "display_name": context.user_name},
        "content": context.text[:8_000],
        "attachments": context.current_attachments[:12],
    }
    if context.reply_to:
        trigger["quote"] = {
            "message_id": context.reply_to.get("message_id"),
            "content": str(context.reply_to.get("content") or "")[:2_000],
        }
    elif context.reply_seq is not None:
        trigger["quote"] = {"message_id": str(context.reply_seq)}
    return trigger


async def _set_group_processing_reaction(bot: Any, group_id: int, message_seq: int, *, is_add: bool) -> None:
    try:
        async with asyncio.timeout(2):
            await bot.send_group_message_reaction(
                group_id=group_id,
                message_seq=message_seq,
                reaction="32",
                is_add=is_add,
            )
    except Exception as exc:
        action = "添加" if is_add else "移除"
        logger.warning(
            "{}群消息处理表情失败: group_id={} message_seq={} error={}",
            action,
            group_id,
            message_seq,
            type(exc).__name__,
        )


async def _process_queued_agent_request(
    context: AgentRequestContext, history_messages: list[dict[str, Any]], *, bot: Any
) -> None:
    started = False
    group_id = context.group_id
    reaction_started = False
    job_timeout = EnvConfig.AGENT_JOB_TIMEOUT_SECONDS
    queue_timeout = (EnvConfig.PRIVATE_QUEUE_TIMEOUT_SECONDS or job_timeout) if group_id is None else job_timeout

    async def process() -> bool:
        nonlocal started, reaction_started
        # Only after admission AND the delivery lock belong to us can a private
        # turn start consuming its execution budget. Group scheduling is unchanged.
        if group_id is None:
            now = asyncio.get_running_loop().time()
            if (end := deadline.when()) is not None and now >= end:
                raise TimeoutError
            deadline.reschedule(now + job_timeout)
            context.private_deadline = deadline
        started = True
        if group_id is not None and _qq_neutral_eligible(context):
            reaction_started = True
            await _set_group_processing_reaction(bot, group_id, context.event_id, is_add=True)
        return await _process_agent_request(context, history_messages)

    try:
        try:
            delivery_key = f"delivery:{_agent_workspace_key(context.user_id, group_id)}"
            async with asyncio.timeout(queue_timeout) as deadline:
                if context.admission is not None:
                    await context.admission.wait()
                if context.group_channel is not None and context.group_channel.decision is not None:
                    context.topic_delivery_key = delivery_key
                    await context.group_channel.run_queued(process)
                else:
                    await run_serialized(delivery_key, process)
        finally:
            context.private_deadline = None
            if group_id is not None and reaction_started:
                await _set_group_processing_reaction(bot, group_id, context.event_id, is_add=False)
    except TimeoutError:
        phase = "delivery" if context.delivery_started else "execution" if started else "queue"
        logger.warning(
            "会话回复超时 group_id={} user_id={} phase={} limit_s={}",
            group_id, context.user_id, phase, job_timeout if started else queue_timeout,
        )
        await _notify_timeout(context, started)


async def _notify_timeout(context: AgentRequestContext, started: bool) -> None:
    if context.delivery_started or not await _may_continue(context):
        return
    notice = "本轮处理超时，请稍后重试。" if started else "等待处理超时，本轮请求尚未开始，请稍后重试。"
    try:
        async with asyncio.timeout(15):
            delivery = await context.deliver(
                lambda: send_messages(context.group_id, context.event_id, {"messages": [agent_reply(notice)]})
            )
            if delivery.errors:
                logger.warning("会话超时提示未送达: {}", delivery.errors)
    except Exception as exc:
        logger.warning("会话超时提示发送失败: {}", type(exc).__name__)


async def _run_agent_turn(
    *,
    bot: Any,
    context: AgentRequestContext,
    history_messages: list[dict[str, Any]],
    previous_reply_payload: dict[str, object] | None,
    original_text: str,
) -> None:
    finalize_message_context = getattr(storage.get_database(), "finalize_message_context", None)
    if callable(finalize_message_context) and context.reply_to != previous_reply_payload:
        try:
            await finalize_message_context(
                time=context.msg_time,
                **context.message_identity,
                reply_context_json=(serialize_agent_payload(context.reply_to) if context.reply_to else None),
            )
        except Exception as exc:
            logger.warning("消息上下文定稿失败（不影响回复）: {}: {}", type(exc).__name__, exc)

    from utils.ens_gate import _ens_prefix

    cleaned = original_text.strip().lstrip("/")
    if cleaned[:3].lower() == "vep":
        _ens_prefix.set("vep")
    elif cleaned[:2].lower() == "ve":
        _ens_prefix.set("ve")
    else:
        _ens_prefix.set("")

    if context.group_channel:
        await context.group_channel.interrupt()
        context.group_channel.forward(context)
    await _process_queued_agent_request(context, history_messages, bot=bot)



@driver.on_shutdown
async def on_shutdown():
    from utils.browser_capture import close_browser

    async with AsyncExitStack() as cleanup:
        cleanup.callback(setattr, storage, "messages_db", None)
        cleanup.push_async_callback(close_browser)
        cleanup.push_async_callback(stop_monitoring)
        import_module("skills.ens-weather.tools.ens_professional").clear_ens_cache()


@driver.on_startup
async def on_startup():
    messages_db = await _run_database(get_engine(), MessageDatabase)
    await messages_db.qq_sessions.interrupt()
    storage.messages_db = messages_db
    start_monitoring()
    if EnvConfig.IMAGE_AUTO_CLEANUP:
        try:
            cleaned_attachments = await messages_db.cleanup_expired_attachments()
            if cleaned_attachments:
                logger.info("已清理过期消息附件: {}", cleaned_attachments)
        except Exception as exc:
            logger.warning("消息附件维护失败: {}: {}", type(exc).__name__, exc)

    add_daily_job(scheduler, CACHE_CLEANUP_JOB_ID, run_daily_cache_cleanup)
    scheduler.add_job(
        run_private_jobs, "interval", seconds=15, id="hyperbot_private_atlas",
        replace_existing=True, max_instances=1, coalesce=True,
    )

    scheduler.add_job(
        run_group_jobs, "interval", seconds=15, id="hyperbot_group_agent",
        replace_existing=True, max_instances=1, coalesce=True,
    )


async def run_group_jobs():
    from .group_worker import poll_groups

    await poll_groups(storage.get_database())


async def run_private_jobs():
    from .private_worker import poll_private

    await poll_private(storage.get_database())


async def run_daily_cache_cleanup() -> None:
    """Run bounded cache maintenance once per day."""
    if EnvConfig.IMAGE_AUTO_CLEANUP:
        try:
            cleaned_attachments = await storage.get_database().cleanup_expired_attachments()
            if cleaned_attachments:
                logger.info("每日清理过期消息附件: {}", cleaned_attachments)
        except Exception as exc:
            logger.warning("每日消息附件清理失败: {}: {}", type(exc).__name__, exc)


@common.handle()
async def handle_common(bot: Bot, event: MessageEvent):
    if str(bot.self_id) != str(event.self_id):
        logger.warning("忽略机器人账号与事件账号不匹配的 QQ 消息")
        return
    try:
        async with AsyncExitStack() as scope:
            await _handle_common(bot, event, scope)
    except asyncio.CancelledError as exc:
        if exc.args != (QQ_REQUEST_CANCELLED,):
            raise


async def _store_incoming(
    db: MessageDatabase, ctx: AgentRequestContext, key: QqSessionKey, scope: AsyncExitStack,
    *, raw_text: str, needs_forward: bool,
):
    """Keep insertion and ingress cleanup registration under the same workspace lock."""
    result = await db.insert(
        time=ctx.msg_time,
        msg_id=ctx.event_id,
        user_id=key.user_id,
        sender_user_id=key.user_id,
        group_id=key.group_id,
        user_name=ctx.user_name,
        user_nickname=ctx.user_nickname,
        user_card=ctx.user_card,
        role="user" if key.user_id != key.bot_id else "assistant",
        content=raw_text,
        bot_user_id=key.bot_id,
        directly_mentions_bot=ctx.direct_mention,
        raw_segments_json=segments_to_raw_json(ctx.event.data.segments),
        normalized_version=NORMALIZED_VERSION,
        normalized_status="partial" if needs_forward else "complete",
        track_qq_ingress=ctx.admission is not None,
    )
    lifecycle = getattr(db, "qq_lifecycle", None)
    if lifecycle is not None and ctx.admission is not None and result is not None and (result.inserted or result.resume_ingress):
        platform_key = platform_message_key(
            msg_id=ctx.event_id, user_id=key.user_id, group_id=key.group_id, bot_user_id=key.bot_id,
        )
        if platform_key is not None:
            scope.push_async_callback(lifecycle.finish_ingress, platform_key)
    return result


async def _admit_incoming(
    db: MessageDatabase, ctx: AgentRequestContext, key: QqSessionKey, scope: AsyncExitStack,
    *, raw_text: str, needs_forward: bool,
) -> int | None:
    """Return the stored timestamp, or None after handling a cancellation command."""
    cancel = _read_cancel_command(ctx.event.data.segments)
    if find_pending(key, ctx.event_id) is not None:
        await common.finish()
    if cancel is None and key.user_id != key.bot_id:
        ctx.admission = reserve(key, ctx.event_id)
    if ctx.admission is not None:
        scope.callback(ctx.admission.release)

    workspace = _agent_workspace_key(ctx.user_id, key.group_id)
    inserted = await run_serialized(
        f"qq-ingress:{key.bot_id}:{workspace}",
        lambda: _store_incoming(db, ctx, key, scope, raw_text=raw_text, needs_forward=needs_forward),
    )
    if inserted is not None and not inserted.inserted and not getattr(inserted, "resume_ingress", False):
        logger.info("忽略已处理的平台消息: group_id={} message_seq={}", key.group_id, ctx.event_id)
        await common.finish()
    if key.user_id == key.bot_id:
        await common.finish()
    if cancel is not None:
        await _cancel_qq_request(key, int(cancel[1]) if cancel[1] else ctx.reply_seq)
        return None
    if ctx.admission is None:
        await common.finish()
    ctx.message_id = inserted.message_id if inserted is not None else None
    lifecycle = getattr(db, "qq_lifecycle", None)
    if (
        key.group_id is not None and ctx.message_id is not None and lifecycle is not None
        and not await lifecycle.permits(key.bot_id, key.group_id, key.user_id, ctx.message_id, ctx.event_id)
    ):
        await common.finish()
    return getattr(inserted, "time", ctx.msg_time)


async def _normalize_incoming(
    bot: Bot, db: MessageDatabase, ctx: AgentRequestContext, stored_time: int,
    *, raw_text: str, needs_forward: bool, audio: list[MediaItem], videos: list[MediaItem],
) -> NormalizedMessage:
    normalized = await normalize_segments(bot, ctx.event.data.segments)
    text = normalized.content or ctx.text
    if ctx.reply_seq:
        ctx.reply_to, _ = await build_reply_context(
            bot, ctx.event, ctx.reply_seq, ctx.group_id, db, load_images=False,
            workspace_key=_agent_workspace_key(ctx.user_id, ctx.group_id),
            memory_dir=_agent_memory_dir(ctx.user_id, ctx.group_id),
        )
        if ctx.reply_to:
            text = _remove_structured_reply_marker(text, ctx.reply_seq)
    ctx.text = _with_media_placeholders(text, audio, videos)
    if not ctx.text and not ctx.reply_to and not ctx.event.is_tome():
        await common.finish()

    update = getattr(db, "update_message_normalization", None)
    if callable(update) and (ctx.text != raw_text or needs_forward):
        await update(
            time=stored_time, **ctx.message_identity, content=ctx.text,
            raw_segments_json=normalized.raw_segments_json,
            normalized_version=normalized.normalized_version, normalized_status=normalized.status,
        )
    finalize = getattr(db, "finalize_message_context", None)
    if ctx.reply_to and callable(finalize):
        await finalize(
            time=stored_time, **ctx.message_identity, reply_context_json=serialize_agent_payload(ctx.reply_to),
        )
    if normalized.derived_messages:
        await db.replace_derived_messages(
            **({"parent_message_id": ctx.message_id} if ctx.message_id is not None else {}),
            parent_msg_time=ctx.msg_time, parent_msg_id=ctx.event_id,
            user_id=int(ctx.user_id), group_id=ctx.group_id, role="user",
            derived_messages=normalized.derived_messages, normalized_version=NORMALIZED_VERSION,
        )
    return normalized


async def _gate_incoming(db: MessageDatabase, ctx: AgentRequestContext, key: QqSessionKey, scope: AsyncExitStack):
    # This snapshot informs the gateway. The queued turn loads its own
    # session history, which may include a reply delivered while it waited.
    history = await db.prepare_message(
        key.user_id, key.group_id, query_numbers=EnvConfig.QUERY_MESSAGE_NUMBERS,
        before_time=ctx.msg_time, bot_user_id=key.bot_id,
    )
    if key.group_id is None:
        permitted = await message_gateway(ctx.event, history)
    else:
        from .group_channel import GroupChannel, ingress

        ctx.group_channel = GroupChannel(
            ctx.event, key.group_id, ctx.user_id, ctx.event_id, ctx.reply_seq, _group_member_role(ctx.event),
        )
        ctx.group_channel.call_text = ctx.text if ctx.call_only else ""
        scope.push_async_callback(ctx.group_channel.close)
        with ingress.set(ctx.group_channel):
            permitted = await message_gateway(ctx.event, history)
        ctx.call_only = bool(ctx.group_channel.call_text)
    if not permitted:
        await common.finish()

    if ctx.message_id is not None:
        enqueue = asyncio.create_task(db.qq_sessions.enqueue(key, ctx.message_id))
        scope.push_async_callback(_close_qq_turn, ctx.message_id, enqueue)
        if not await asyncio.shield(enqueue):
            await common.finish()
    return history


async def _load_incoming_assets(
    bot: Bot, db: MessageDatabase, ctx: AgentRequestContext, scope: AsyncExitStack,
    media: tuple[list[MediaItem], list[MediaItem], list[MediaItem]], file_items: list[MessageFileItem],
) -> tuple[list[StagedMessageFile], PendingAttachments]:
    """Start all downloads only after admission and the reply gate."""
    workspace = _agent_workspace_key(ctx.user_id, ctx.group_id)
    memory_dir = _agent_memory_dir(ctx.user_id, ctx.group_id)
    quote = None
    if ctx.reply_seq:
        quote = build_reply_context(
            bot, ctx.event, ctx.reply_seq, ctx.group_id, db, workspace_key=workspace, memory_dir=memory_dir,
        )
    files = stage_message_files(
        bot, file_items, memory_dir=memory_dir, workspace_key=workspace, message_time=ctx.msg_time,
        message_id=ctx.message_id, user_id=ctx.user_id, group_id=ctx.group_id,
    )
    downloaded, staged, (payload, ctx.quoted_images) = await _collect_incoming_assets(
        download_media(*media), files, quote,
    )
    pending = PendingAttachments(staged)
    scope.callback(pending.close)
    ctx.images, ctx.audio, ctx.videos = downloaded
    ctx.reply_to = payload or ctx.reply_to

    if (
        ctx.reply_seq is None and not any(downloaded) and not file_items
        and requests_recent_media(ctx.text)
    ):
        try:
            ctx.recent_images, ctx.recent_attachments, sequence = await hydrate_recent_media_context(
                bot, ctx.event, user_id=int(ctx.user_id), group_id=ctx.group_id,
                before_time=ctx.msg_time, messages_db=db, workspace_key=workspace, memory_dir=memory_dir,
            )
            if sequence is not None and ctx.admission is not None and (ctx.recent_images or ctx.recent_attachments):
                ctx.admission.sources |= {str(sequence)}
        except Exception as exc:
            logger.warning("按需恢复近期媒体失败（不影响回复）: {}: {}", type(exc).__name__, exc)
    return staged, pending


async def _save_media(db: MessageDatabase, ctx: AgentRequestContext):
    media = [resolve_media(image, "image") for image in ctx.images] if EnvConfig.IMAGE_ENABLED else []
    media.extend(resolve_media(item, "audio") for item in ctx.audio)
    media.extend(resolve_media(item, "video") for item in ctx.videos)
    if not media:
        return []
    try:
        return await db.insert_media(
            msg_time=ctx.msg_time, **ctx.message_identity, msg_id=ctx.event_id,
            user_id=int(ctx.user_id), group_id=ctx.group_id, media=media,
        )
    except Exception as exc:
        logger.warning("⚠️ 媒体保存失败（不影响主流程）: {}", exc)
        return []


async def _index_files(
    db: MessageDatabase, ctx: AgentRequestContext, staged: list[StagedMessageFile], pending: PendingAttachments,
):
    if not staged or not hasattr(db, "insert_attachment"):
        return
    expires_at = int(time.time() * 1000) + EnvConfig.MEDIA_TTL_DAYS * 86400 * 1000
    for item in staged:
        try:
            await pending.index(
                db, item, msg_time=ctx.msg_time, **ctx.message_identity, msg_id=ctx.event_id,
                user_id=int(ctx.user_id), group_id=ctx.group_id, kind="file", expires_at=expires_at,
            )
        except Exception as exc:
            logger.warning("⚠️ 文件附件索引失败（不影响主流程）: {}", exc)


async def _save_enriched_text(
    db: MessageDatabase, ctx: AgentRequestContext, normalized: NormalizedMessage, text: str, source: str,
):
    update = getattr(db, "update_message_normalization", None)
    if ctx.message_id is None or not callable(update):
        return
    try:
        await update(
            time=ctx.msg_time, message_id=ctx.message_id, content=text, raw_segments_json=None,
            normalized_version=normalized.normalized_version, normalized_status=normalized.status,
        )
    except Exception as exc:
        logger.warning("{}历史保存失败（本轮仍可使用）: {}", source, type(exc).__name__)


def _attachment_ref(item, kind: str) -> dict[str, object]:
    return dict(build_agent_attachment_payload(
        kind=kind, mime_type=item.mime_type, file_name=item.file_name, path=item.virtual_path,
    ))


async def _enrich_incoming(
    db: MessageDatabase, ctx: AgentRequestContext, normalized: NormalizedMessage,
    staged: list[StagedMessageFile], pending: PendingAttachments,
):
    persisted = await _save_media(db, ctx)
    image_count = sum(getattr(item, "kind", None) == "image" for item in persisted)
    text, transcribed = await transcribe_message_audio(ctx.text, ctx.audio)
    if transcribed:
        ctx.audio = []
        await _save_enriched_text(db, ctx, normalized, text, "语音转写")
    ctx.text = _remove_attached_image_placeholders(text, image_count).strip()

    await _index_files(db, ctx, staged, pending)
    ocr_text, documents = await parse_staged_files(staged, EnvConfig.DOCUMENT_PARSING)
    if ocr_text:
        ctx.text = f"{ctx.text}\n\n{ocr_text}".strip()
        await _save_enriched_text(db, ctx, normalized, f"{text}\n\n{ocr_text}".strip(), "OCR 结果")
        logger.info(
            "DeepSeek OCR 完成 files={} pages={} chars={}",
            len(documents), sum(doc.page_count for doc in documents), sum(len(doc.text) for doc in documents),
        )

    ctx.current_attachments = [_attachment_ref(item, item.kind) for item in persisted]
    ctx.current_attachments.extend(_attachment_ref(item, "file") for item in staged)
    known = {str(item.get("path", "")) for item in ctx.current_attachments}
    ctx.attachments = ctx.current_attachments + [
        item for item in ctx.recent_attachments if str(item.get("path", "")) not in known
    ]
    if ctx.recent_attachments:
        ctx.text = f"{ctx.text}\n[以上附件来自用户刚才发送的历史消息]".strip()


def _restore_call(event: MessageEvent) -> tuple[MessageEvent, bool]:
    """Recover a nickname stripped in place by Milky without mutating other matchers' input."""
    original = getattr(event, "original_message", None)
    if not original:
        return event, is_bare_call(event.data.segments, event.self_id, EnvConfig.BOT_NICKNAMES)
    if any(part.type not in {"text", "markdown", "mention"} for part in original):
        return event, False
    source = original.to_elements()
    if not is_bare_call(source, event.self_id, EnvConfig.BOT_NICKNAMES):
        return event, False
    if source == event.data.segments:
        return event, True
    data = event.data.model_copy(update={"segments": source})
    return event.model_copy(update={"data": data}), True


async def _handle_common(bot: Bot, event: MessageEvent, scope: AsyncExitStack):
    db = storage.get_database()
    msg_time = time.time_ns() // 1_000_000
    if EnvConfig.AGENT_MODULE_ENABLED is False:
        await common.finish(f"{EnvConfig.BOT_NAME}飞升了,暂时不可用")

    user_id = event.get_user_id()
    user_name, nickname, card = sender_names_from_milky_message(event.data)
    group_id = event.data.group.group_id if event.data.group else None
    key = QqSessionKey(int(event.self_id), group_id, int(user_id))
    event, call_only = _restore_call(event)
    segments = event.data.segments
    if all(part.get("type") == "text" and not (part.get("data", {}).get("text") or "").strip() for part in segments):
        return
    direct_mention = segments_directly_mention_user(segments, event.self_id)
    text, images, audio, videos = await message_extract(segments)
    files = extract_message_files(segments)
    reply_seq = reply_seq_from_segments(segments)
    ctx = AgentRequestContext(
        event=event, event_id=event.data.message_seq, msg_time=msg_time,
        user_id=user_id, user_name=user_name, user_nickname=nickname, user_card=card, group_id=group_id,
        text=text, reply_seq=reply_seq, direct_mention=direct_mention, call_only=call_only, quoted_images=[], images=[], videos=[],
    )
    raw_text = _with_media_placeholders(_remove_structured_reply_marker(text, reply_seq), audio, videos)
    needs_forward = any(segment.get("type") == "forward" for segment in segments)
    stored_time = await _admit_incoming(db, ctx, key, scope, raw_text=raw_text, needs_forward=needs_forward)
    if stored_time is None:
        return

    deadline = await scope.enter_async_context(asyncio.timeout(EnvConfig.AGENT_JOB_TIMEOUT_SECONDS))
    normalized = await _normalize_incoming(
        bot, db, ctx, stored_time, raw_text=raw_text, needs_forward=needs_forward, audio=audio, videos=videos,
    )
    history = await _gate_incoming(db, ctx, key, scope)
    original_text, previous_reply = ctx.text, ctx.reply_to
    staged, pending = await _load_incoming_assets(bot, db, ctx, scope, (images, audio, videos), files)
    await _enrich_incoming(db, ctx, normalized, staged, pending)
    if ctx.message_id is None:
        ctx.admission = None
    deadline.reschedule(None)
    await _run_agent_turn(
        bot=bot, context=ctx, history_messages=history,
        previous_reply_payload=previous_reply, original_text=original_text,
    )
