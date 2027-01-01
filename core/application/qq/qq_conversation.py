"""A single authenticated QQ foreground turn and its matching delivery."""

import logging
import re
from dataclasses import replace

from core.application.qq.group_turn import GroupRun
from core.application.qq.private_turn import PrivateChatRun
from core.application.qq.qq_turn import bind_turn, current_turn
from core.concurrency import conversation_workspace_key
from core.contracts import AgentCore, AgentRequest, AgentResponse, ConversationRef, DeliveryPort
from core.contracts.sessions import ConversationStore

from .qq_request import QqRequest

logger = logging.getLogger(__name__)

# Obsolete command text (especially approval replies) must never become an ordinary tool prompt.
_RETIRED = re.compile(
    r"^/(?:atlas|群助手|学习|回答|通知|跟进|目标|私有技能|电脑|审批|流程|成果|信箱|作品|团队|主动|例行)(?:\s|$)", re.I
)


def _group_checkpoint(ctx: QqRequest, database: ConversationStore | None):
    """Attach provenance to the current admission before reading any stored model messages."""
    from core.application.qq.checkpoints import GroupCheckpoint
    from core.contracts.recovery import GroupSources

    admission = ctx.admission
    if admission is None or ctx.message_id is None or database is None or ctx.group_id is None:
        return None
    key = admission.key
    group_id = ctx.group_id

    async def authorize(prior):
        if ctx.group_channel:
            ctx.group_channel.sources.update(prior.sequences)
        valid = await database.qq_lifecycle.permits_checkpoint(
            key.bot_id, group_id, key.user_id, prior.trigger_id, prior.sequences,
        )
        if valid:
            admission.sources |= prior.sequences
        return valid

    sources = GroupSources(trigger_id=ctx.message_id, sequences=admission.sources | {str(ctx.event_id)})
    return GroupCheckpoint(sources, authorize)


def _authorize(ctx: QqRequest, target: ConversationRef, request: AgentRequest, *, database, persist_group: bool):
    """Bind only authenticated source facts, never model input or quoted text."""
    actor = str(ctx.user_id)
    bot = ctx.source.bot_id
    kind, peer = ("private", actor) if ctx.group_id is None else ("group", str(ctx.group_id))
    if (
        not bot
        or not ctx.admitted
        or request.workspace_key != conversation_workspace_key(actor, ctx.group_id)
        or request.current.conversation != target
        or target.platform != "qq"
        or (target.kind, target.conversation_id, target.account_id) != (kind, peer, bot)
        or request.current.sender.id != actor
        or request.current.sender.role != ctx.source.member_role
        or request.current.message_id != str(ctx.event_id)
        or request.execution_profile != "qq"
        or request.allow_silent_reply != ctx.allow_silent_reply
    ):
        raise PermissionError("QQ identity mismatch or reused turn")
    if ctx.group_id is None:
        return PrivateChatRun(
            actor, input_text=ctx.task_text,
        )
    addressed = not ctx.allow_silent_reply
    checkpoint = _group_checkpoint(ctx, database) if addressed and persist_group else None
    return GroupRun(
        actor, ctx.group_id, bot_id=bot, addressed=addressed, checkpoint=checkpoint,
        input_text=ctx.task_text,
    )


class QqConversation:
    """Bind one validated request and the exact response eligible for one delivery."""

    def __init__(self, context: QqRequest, target: ConversationRef, core: AgentCore, delivery: DeliveryPort, *, database: ConversationStore | None = None, persist_group: bool = False):
        self.context, self.target = context, target
        self.core, self.delivery = core, delivery
        self.database = database
        self.persist_group = persist_group
        self.scope = self.response = None
        self.closed = self.sent = False

    @property
    def can_notify_quota(self) -> bool:
        return isinstance(self.scope, PrivateChatRun) or (
            isinstance(self.scope, GroupRun) and self.scope.addressed
        )

    @property
    def should_notify_quota(self) -> bool:
        return self.scope is not None and self.can_notify_quota and self.scope.low_weekly_quota

    async def run(self, request, *, tools=(), progress_reporter=None):
        if self.closed or self.scope is not None:
            raise PermissionError("QQ identity mismatch or reused turn")
        ctx = self.context
        self.scope = _authorize(
            ctx, self.target, request, database=self.database, persist_group=self.persist_group,
        )
        self.scope.attachment_paths.update(
            path for item in (*ctx.current_attachments, *ctx.attachments, *ctx.recent_attachments)
            if isinstance(path := item.get("path"), str)
        )
        if _RETIRED.match(ctx.text.strip()):
            self.response = AgentResponse(text="这条指令已下线，请直接发消息提问。")
        else:
            with bind_turn(self.scope):
                if current_turn(ctx.user_id, ctx.group_id) is not self.scope:
                    raise PermissionError("wrong QQ scope")
                self.response = await self.core.run(request, tools=tools, progress_reporter=progress_reporter)
            if self.response.error_code == "weekly_quota_exceeded" and not self.can_notify_quota:
                # Settle a proactive turn silently before the orchestrator routes failures to QQ.
                self.response = replace(
                    self.response, status="silent", should_reply=False, text="", artifacts=(), citations=(),
                )
        return self.response

    async def send(self, target, response):
        if self.closed or self.sent or self.response is None or response is not self.response or target != self.target:
            raise PermissionError("invalid QQ delivery")
        self.sent = True
        return await self.context.deliver(lambda: self._deliver(target, response))

    async def _deliver(self, target, response):
        with bind_turn(None):
            if self.closed or self.scope is None:
                raise PermissionError("QQ turn closed before delivery")
            verifier = self.scope.file_verifier
            if verifier and not await verifier.current():
                raise PermissionError("workspace changed after verification")
            receipt = await self.delivery.send(target, response)
            if self.scope.delivery_hooks and receipt.delivered_text:
                refs = receipt.text_message_refs if receipt.text_message_refs is not None else receipt.message_refs
                await self._confirm(
                    self.scope.delivery_hooks, {ref.message_id for ref in refs if ref.conversation == target},
                    response.status == "success",
                )
            return receipt

    async def _confirm(self, hooks, sequences: set[str], success: bool) -> None:
        trigger = self.context.message_id
        journal = None
        if self.context.admission and self.database is not None and trigger is not None:
            try:
                await self.database.qq_sessions.record_confirmation(trigger, sequences, success)
                journal = self.database.qq_sessions
            except Exception:
                logger.exception("Could not journal delivery confirmation for trigger %s", trigger)
        try:
            await hooks.delivered(sequences, success)
            if journal is not None and trigger is not None:
                await journal.finish_confirmation(trigger)
        except Exception as exc:
            logger.warning("Unresolved task confirmation for trigger %s (%s)", trigger, type(exc).__name__)

    async def close(self):
        self.closed = True
        if self.scope and self.scope.delivery_hooks:
            await self.scope.delivery_hooks.close()
        self.response = self.scope = None


def conversation_for(context, target, core, delivery, *, database: ConversationStore | None = None, persist_group: bool = False):
    return QqConversation(context, target, core, delivery, database=database, persist_group=persist_group)
