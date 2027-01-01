# ruff: noqa: E402

import asyncio
import re
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass, field, fields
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

from core.adapters.milky import storage
from core.adapters.milky.attachments import (
    PendingAttachments,
    cleanup_staged_message_files,
    extract_message_files,
    stage_message_files,
)
from core.adapters.milky.bindings import QqDelivery, QqHistoryStore
from core.adapters.milky.bindings.milky_services import milky_services
from core.adapters.milky.document_parsing import parse_staged_files
from core.adapters.milky.gateway import is_bare_call, message_gateway
from core.adapters.milky.message import (
    download_media,
    message_extract,
    outgoing_message_content,  # noqa: F401  # re-exported: tests and callers read it from this module
    send_messages,
)
from core.adapters.milky.message_normalizer import NORMALIZED_VERSION, normalize_segments, segments_to_raw_json
from core.adapters.milky.quota import claim_weekly_warning
from core.adapters.milky.reply_context import (
    build_reply_context,
    hydrate_recent_media_context,
    reply_seq_from_segments,
    requests_recent_media,
    segments_directly_mention_user,
    sender_names_from_milky_message,
)
from core.application.neutral_core import HyperBotCore
from core.application.qq.qq_conversation import conversation_for
from core.application.qq.qq_orchestration import QqTurnService
from core.application.qq.qq_request import QqRequest, QqSource
from core.application.qq.qq_request import eligible as _qq_neutral_eligible  # noqa: F401  # Exposed for callers checking prepared inputs.
from core.application.qq.session_admission import (
    QQ_REQUEST_CANCELLED,
    CancelRequest,
    admit_incoming,
    cancel_group_work,
    enqueue_turn,
)
from core.bootstrap.services import host
from core.bridge.client import AcpRuntime, clear_group_memory, worker
from core.concurrency import conversation_workspace_key, run_serialized
from core.contracts import ConversationRef, GateDecision
from core.contracts.message_envelope import (
    build_agent_attachment_payload,
    serialize_agent_payload,
)
from core.contracts.message_envelope import content_for_persisted_images as _remove_attached_image_placeholders
from core.contracts.sessions import QqSessionKey, QqTurnContext
from core.contracts.transcript import reply as agent_reply
from core.infrastructure.configs import config_scope, current_config
from core.infrastructure.database import MessageDatabase, get_engine
from core.infrastructure.database.engine import _run_database
from core.infrastructure.media.speech_recognition import transcribe_message_audio
from core.infrastructure.paths import state_dir
from core.media import resolve_media
from core.timeutil import add_daily_job

if TYPE_CHECKING:
    from core.adapters.milky.attachments import MessageFileItem, StagedMessageFile
    from core.adapters.milky.message import MediaItem
    from core.adapters.milky.message_normalizer import NormalizedMessage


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
            from core.adapters.milky.group_channel import withdraw
            withdraw(bot_id, event.data.peer_id, message_id=str(event.data.message_seq))
        return
    group_id = event.data.group_id
    user_id = bot_id if isinstance(event, GroupDisbandEvent) else event.data.user_id
    active = isinstance(event, GroupMemberIncreaseEvent)

    async def apply_notice():
        whole_group = user_id == bot_id
        changed = await messages_db.qq_lifecycle.membership(bot_id, group_id, 0 if whole_group else user_id, event.time, active=active)
        if changed and not active:
            cancel_group_work(bot_id, group_id, user_id=None if whole_group else user_id)
            from core.adapters.milky.group_channel import withdraw
            withdraw(bot_id, group_id, actor=None if whole_group else str(user_id), disband=whole_group)
            if whole_group:
                await clear_group_memory(bot_id, group_id)

    await run_serialized(f"qq-membership:{bot_id}:{group_id}", apply_notice)


prompt_runtime = AcpRuntime(milky_services)
driver = get_driver()

common = on_message(priority=10)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
CACHE_CLEANUP_JOB_ID = "hyperbot_daily_cache_cleanup"
_CANCEL_COMMAND = re.compile(r"^/cancel(?:\s+(\d{1,19}))?$", re.IGNORECASE)


@dataclass(slots=True, kw_only=True)
class AgentRequestContext(QqRequest):
    """Transport inputs remain here. The turn service consumes only the QQ request."""

    event: MessageEvent
    source: QqSource = field(init=False)
    # Direct callers provide an already admitted turn. Matcher ingress starts closed.
    gate: GateDecision = GateDecision(True, reason="preauthorized")

    def __post_init__(self):
        segments = getattr(getattr(self.event, "data", None), "segments", ()) or ()
        authored_text = "\n".join(
            segment.get("data", {}).get("text" if kind == "text" else "content") or ""
            for segment in segments if (kind := segment.get("type")) in {"text", "markdown"}
        ).strip()
        is_tome = getattr(self.event, "is_tome", None)
        self.source = QqSource(
            bot_id=str(getattr(self.event, "self_id", "") or ""),
            member_role=_group_member_role(self.event),
            authored_text=authored_text,
            to_me=bool(is_tome()) if callable(is_tome) else False,
        )

    def prepared(self) -> QqRequest:
        """Drop the native event while sharing the live admission and downloaded media."""
        return QqRequest(**{item.name: getattr(self, item.name) for item in fields(QqRequest)})


def _agent_workspace_key(user_id: str, group_id: int | None) -> str:
    return conversation_workspace_key(user_id, group_id)


def _agent_memory_dir(user_id: str, group_id: int | None) -> Path:
    working_dir = state_dir().absolute() / "sandbox"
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


def _read_cancel_command(segments, reply_seq: int | None) -> CancelRequest | None:
    if any(segment.get("type") not in {"reply", "mention", "text"} for segment in segments):
        return None
    text = "".join(str(segment.get("data", {}).get("text", "")) for segment in segments if segment.get("type") == "text")
    match = _CANCEL_COMMAND.fullmatch(text.strip())
    return CancelRequest(int(match[1]) if match[1] else reply_seq) if match else None


async def _send_qq_text(group_id: int | None, reply_id: int | None, text: str):
    return await send_messages(group_id, reply_id, {"messages": [agent_reply(text)]})


_turns = QqTurnService(
    database=storage.get_database,
    send_text=_send_qq_text,
    open_session=lambda *args, **kw: conversation_for(*args, **kw, persist_group=True),
    claim_warning=claim_weekly_warning,
)


async def _run_qq_neutral(
    context: QqRequest, history_messages: list[dict[str, Any]], turn: QqTurnContext | None = None,
) -> bool:
    """Wire the foreground runtime and the QQ platform ports for one turn."""
    async def load_history(_query):
        return turn.history if turn is not None else history_messages

    async def send_text(_target: ConversationRef, text: str):
        return await _send_qq_text(context.group_id, await _turns.reply_id(context), text)

    return await _turns.run(
        context, turn,
        core=HyperBotCore(prompt_runtime),
        history=QqHistoryStore(
            database=storage.get_database(), loader=load_history,
            session_trigger_id=context.message_id if turn is not None else None,
        ),
        delivery=QqDelivery(text_sender=send_text),
        history_limit=current_config().QUERY_MESSAGE_NUMBERS,
    )


async def _process_agent_request(
    context: QqRequest, history_messages: list[dict[str, Any]] | None = None,
) -> bool:
    return await _turns.process(
        context, history_messages, run=_run_qq_neutral, history_limit=current_config().QUERY_MESSAGE_NUMBERS,
    )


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
    context: QqRequest, history_messages: list[dict[str, Any]], *, bot: Any,
) -> None:
    async def react(add: bool):
        if context.group_id is not None:
            await _set_group_processing_reaction(bot, context.group_id, context.event_id, is_add=add)

    snapshot = current_config()
    await _turns.queue(
        context, lambda: _process_agent_request(context, history_messages),
        reaction=react,
        serialize=run_serialized,
        job_timeout=snapshot.AGENT_JOB_TIMEOUT_SECONDS,
        private_queue_timeout=snapshot.PRIVATE_QUEUE_TIMEOUT_SECONDS,
    )


async def _run_agent_turn(
    *,
    bot: Any,
    context: QqRequest,
    history_messages: list[dict[str, Any]],
    previous_reply_payload: dict[str, object] | None,
    original_text: str,
) -> None:
    await _turns.prepare(context, previous_reply_payload, original_text)
    await _process_queued_agent_request(context, history_messages, bot=bot)


@driver.on_shutdown
async def on_shutdown():
    from core.infrastructure.browser_capture import close_browser

    async with AsyncExitStack() as cleanup:
        cleanup.callback(setattr, storage, "messages_db", None)
        cleanup.push_async_callback(close_browser)
        cleanup.push_async_callback(worker.close)


@driver.on_startup
async def on_startup():
    config = host(driver).configuration()
    messages_db = await _run_database(get_engine(), lambda: MessageDatabase(media_ttl_days=config.MEDIA_TTL_DAYS))
    await messages_db.qq_sessions.interrupt()
    storage.messages_db = messages_db
    if host(driver).configuration().IMAGE_AUTO_CLEANUP:
        try:
            cleaned_attachments = await messages_db.cleanup_expired_attachments()
            if cleaned_attachments:
                logger.info("已清理过期消息附件: {}", cleaned_attachments)
        except Exception as exc:
            logger.warning("消息附件维护失败: {}: {}", type(exc).__name__, exc)

    add_daily_job(scheduler, CACHE_CLEANUP_JOB_ID, run_daily_cache_cleanup)
    await worker.start(config)


async def run_daily_cache_cleanup() -> None:
    """Run bounded cache maintenance once per day."""
    if host(driver).configuration().IMAGE_AUTO_CLEANUP:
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
            scope.enter_context(config_scope(host(driver).configuration()))
            await _handle_common(bot, event, scope)
    except asyncio.CancelledError as exc:
        if exc.args != (QQ_REQUEST_CANCELLED,):
            raise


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
    snapshot = current_config()
    async def load_history(limit: int):
        return await db.prepare_message(
            key.user_id, key.group_id, query_numbers=min(limit, snapshot.QUERY_MESSAGE_NUMBERS),
            before_time=ctx.msg_time, bot_user_id=key.bot_id,
        )

    if key.group_id is None:
        permitted = await message_gateway(ctx.event, load_history)
    else:
        from core.adapters.milky.group_channel import GroupChannel, ingress

        ctx.group_channel = GroupChannel(
            ctx.event, key.group_id, ctx.user_id, ctx.event_id, ctx.reply_seq,
        )
        ctx.group_channel.call_text = ctx.text if ctx.call_only else ""
        scope.push_async_callback(ctx.group_channel.close)
        with ingress.set(ctx.group_channel):
            permitted = await message_gateway(ctx.event, load_history)
        ctx.group_channel.detach_event()
        ctx.call_only = bool(ctx.group_channel.call_text)
    ctx.gate = GateDecision(bool(permitted), reason="qq_gateway")
    if not ctx.gate.should_reply:
        await common.finish()

    if ctx.message_id is not None:
        if not await enqueue_turn(db.qq_sessions, key, ctx.message_id, scope):
            await common.finish()
        # The queued turn reads its own session after earlier replies have settled.
        return []
    # Stores without a persistent trigger cannot start a QQ session.
    return await load_history(snapshot.QUERY_MESSAGE_NUMBERS)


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
    media = [resolve_media(image, "image") for image in ctx.images] if current_config().IMAGE_ENABLED else []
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
    expires_at = int(time.time() * 1000) + current_config().MEDIA_TTL_DAYS * 86400 * 1000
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
    ocr_text, documents = await parse_staged_files(staged, current_config().DOCUMENT_PARSING)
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
    snapshot = current_config()
    if not original:
        return event, is_bare_call(event.data.segments, event.self_id, snapshot.BOT_NICKNAMES)
    if any(part.type not in {"text", "markdown", "mention"} for part in original):
        return event, False
    source = original.to_elements()
    if not is_bare_call(source, event.self_id, snapshot.BOT_NICKNAMES):
        return event, False
    if source == event.data.segments:
        return event, True
    data = event.data.model_copy(update={"segments": source})
    return event.model_copy(update={"data": data}), True


async def _handle_common(bot: Bot, event: MessageEvent, scope: AsyncExitStack):
    db = storage.get_database()
    msg_time = time.time_ns() // 1_000_000
    snapshot = current_config()
    if snapshot.HARNESS.mode == "disabled":
        return
    if snapshot.AGENT_MODULE_ENABLED is False:
        await common.finish(f"{snapshot.BOT_NAME}飞升了,暂时不可用")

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
        gate=GateDecision(False, reason="pending"),
        event=event, event_id=event.data.message_seq, msg_time=msg_time,
        user_id=user_id, user_name=user_name, user_nickname=nickname, user_card=card, group_id=group_id,
        text=text, reply_seq=reply_seq, direct_mention=direct_mention, call_only=call_only, quoted_images=[], images=[], videos=[],
    )
    raw_text = _with_media_placeholders(_remove_structured_reply_marker(text, reply_seq), audio, videos)
    needs_forward = any(segment.get("type") == "forward" for segment in segments)
    admission = await admit_incoming(
        db, ctx, key, scope, raw_text=raw_text, raw_segments_json=segments_to_raw_json(segments),
        normalized_version=NORMALIZED_VERSION, needs_forward=needs_forward,
        cancel=_read_cancel_command(segments, reply_seq), serialize=run_serialized,
    )
    if admission.notice:
        await common.finish(admission.notice)
    if admission.stored_time is None:
        await common.finish()

    deadline = await scope.enter_async_context(asyncio.timeout(snapshot.AGENT_JOB_TIMEOUT_SECONDS))
    normalized = await _normalize_incoming(
        bot, db, ctx, admission.stored_time, raw_text=raw_text, needs_forward=needs_forward, audio=audio, videos=videos,
    )
    history = await _gate_incoming(db, ctx, key, scope)
    original_text, previous_reply = ctx.text, ctx.reply_to
    staged, pending = await _load_incoming_assets(bot, db, ctx, scope, (images, audio, videos), files)
    await _enrich_incoming(db, ctx, normalized, staged, pending)
    if ctx.message_id is None:
        ctx.admission = None
    deadline.reschedule(None)
    await _run_agent_turn(
        bot=bot, context=ctx.prepared(), history_messages=history,
        previous_reply_payload=previous_reply, original_text=original_text,
    )
