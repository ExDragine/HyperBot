"""A single authenticated QQ foreground turn and its matching delivery."""

import logging
import re
from dataclasses import replace
from functools import partial

from utils.agent_protocol import AgentCore, AgentRequest, AgentResponse, ConversationRef, DeliveryPort, DeliveryReceipt
from utils.agents.group_turn import GroupRun
from utils.agents.private_turn import PrivateChatRun
from utils.agents.qq_turn import bind_turn, current_turn
from utils.agents.runtime import conversation_workspace_key
from utils.configs import EnvConfig
from utils.llm_factory import create_agent_model

from .qq_request import QqRequest

logger = logging.getLogger(__name__)

# Obsolete command text (especially approval replies) must never become an ordinary tool prompt.
_RETIRED = re.compile(
    r"^/(?:atlas|群助手|学习|回答|通知|跟进|目标|私有技能|电脑|审批|流程|成果|信箱|作品|团队|主动|例行)(?:\s|$)", re.I
)


def decision_model():
    return create_agent_model(
        model=EnvConfig.DECISION_MODEL,
        provider=EnvConfig.DECISION_MODEL_PROVIDER,
        max_retries=0,
        timeout=EnvConfig.AGENT_LLM_TIMEOUT_SECONDS,
        hosted_web=False,
    )


async def claim_weekly_warning(user_id: str, limit: float):
    """Reserve a warning. Only a known unsuccessful delivery may release it."""
    if not limit:
        return None
    from utils.agents.harness_controls import WeeklyQuota

    quota = WeeklyQuota(user_id, limit)
    if warning := await quota.claim_warning():
        key, text = warning
        return text, partial(quota.store.release_warning, key)
    return None


def _group_checkpoint(ctx: QqRequest, database):
    """Attach provenance to the current admission before reading any stored model messages."""
    from utils.agents.qq_tasks import GroupCheckpoint, GroupSources

    admission = ctx.admission
    if admission is None or ctx.message_id is None:
        return None
    key = admission.key

    async def authorize(prior):
        if ctx.group_channel:
            ctx.group_channel.sources.update(prior.sequences)
        valid = await database.qq_lifecycle.permits_checkpoint(
            key.bot_id, ctx.group_id, key.user_id, prior.trigger_id, prior.sequences,
        )
        if valid:
            admission.sources |= prior.sequences
        return valid

    sources = GroupSources(trigger_id=ctx.message_id, sequences=admission.sources | {str(ctx.event_id)})
    return GroupCheckpoint(sources, authorize)


def _authorize(ctx: QqRequest, target: ConversationRef, request: AgentRequest, *, database, on_recovery):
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
            actor, decision_factory=decision_model, input_text=ctx.task_text, on_recovery=on_recovery,
        )
    addressed = not ctx.allow_silent_reply
    checkpoint = _group_checkpoint(ctx, database) if addressed and EnvConfig.GROUP_TASK_PERSISTENCE else None
    return GroupRun(
        actor, ctx.group_id, bot_id=bot, addressed=addressed, checkpoint=checkpoint,
        input_text=ctx.task_text, on_recovery=on_recovery,
    )


async def _confirm_delivery(
    target: ConversationRef, response: AgentResponse, receipt: DeliveryReceipt, *, checkpoint, recovery,
) -> None:
    """Commit task effects only after the text was confirmed, including partial sends."""
    if not receipt.delivered_text:
        return
    if checkpoint:
        try:
            refs = receipt.text_message_refs if receipt.text_message_refs is not None else receipt.message_refs
            checkpoint.record_delivery({ref.message_id for ref in refs if ref.conversation == target})
        except OSError as exc:
            logger.warning("群聊待答问题回执记录失败 (%s)", type(exc).__name__)
    if recovery and response.status == "success":
        try:
            await recovery.clear_recovery()
        except OSError as exc:
            # A cleanup failure must not turn confirmed delivery into a failed send.
            logger.warning("QQ 恢复记录清理失败 (%s)", type(exc).__name__)


class QqConversation:
    """Bind one validated request and the exact response eligible for one delivery."""

    def __init__(self, context: QqRequest, target: ConversationRef, core: AgentCore, delivery: DeliveryPort, *, database=None):
        self.context, self.target = context, target
        self.core, self.delivery = core, delivery
        self.database = database
        self.scope = self.response = None
        self.recovery = None
        self.closed = self.sent = False

    def _remember_recovery(self, task):
        self.recovery = task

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
            ctx, self.target, request, database=self.database, on_recovery=self._remember_recovery,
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
            await _confirm_delivery(
                target, response, receipt, recovery=self.recovery,
                checkpoint=self.scope.checkpoint if isinstance(self.scope, GroupRun) else None,
            )
            return receipt

    async def close(self):
        self.closed = True
        self.response = self.scope = self.recovery = None


def conversation_for(context, target, core, delivery, *, database=None):
    return QqConversation(context, target, core, delivery, database=database)
