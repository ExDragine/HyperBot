"""A single authenticated QQ foreground turn and its matching delivery."""

import logging
import re

from utils.agent_protocol import AgentResponse
from utils.agents.group_turn import GroupRun
from utils.agents.private_turn import PrivateChatRun
from utils.agents.qq_turn import bind_turn, current_turn
from utils.agents.runtime import conversation_workspace_key
from utils.configs import EnvConfig
from utils.llm_factory import create_agent_model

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


def _private_task_text(event) -> str:
    # Model input can include forward summaries, attachment labels, OCR and transcriptions.
    # Only text written in this message may select a checkpoint or answer AskUser.
    segments = getattr(getattr(event, "data", None), "segments", ())
    return "\n".join(
        segment.get("data", {}).get("text" if kind == "text" else "content") or ""
        for segment in segments if (kind := segment.get("type")) in {"text", "markdown"}
    ).strip()


class QqConversation:
    def __init__(self, context, target, core, delivery):
        self.context, self.target = context, target
        self.core, self.delivery = core, delivery
        self.scope = self.response = None
        self.recovery = None
        self.closed = self.sent = False

    def _remember_recovery(self, task):
        self.recovery = task

    async def run(self, request, *, tools=(), progress_reporter=None):
        ctx = self.context
        actor = str(ctx.user_id)
        bot = str(ctx.event.self_id)
        kind, peer = ("private", actor) if ctx.group_id is None else ("group", str(ctx.group_id))
        if (
            self.closed
            or self.scope is not None
            or request.workspace_key != conversation_workspace_key(actor, ctx.group_id)
            or request.current.conversation != self.target
            or self.target.platform != "qq"
            or (self.target.kind, self.target.conversation_id, self.target.account_id) != (kind, peer, bot)
            or request.current.sender.id != actor
        ):
            raise PermissionError("QQ identity mismatch or reused turn")
        if ctx.group_id is None:
            self.scope = PrivateChatRun(
                actor, decision_factory=decision_model, input_text=_private_task_text(ctx.event),
                on_recovery=self._remember_recovery,
            )
        else:
            self.scope = GroupRun(actor, ctx.group_id, bot_id=bot, addressed=not request.allow_silent_reply)
        if _RETIRED.match(ctx.text.strip()):
            self.response = AgentResponse(text="这条指令已下线，请直接发消息提问。")
        else:
            with bind_turn(self.scope):
                if current_turn(ctx.user_id, ctx.group_id) is not self.scope:
                    raise PermissionError("wrong QQ scope")
                self.response = await self.core.run(request, tools=tools, progress_reporter=progress_reporter)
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
            if self.recovery and response.status == "success" and receipt.delivered_text:
                try:
                    await self.recovery.clear_recovery()
                except OSError as exc:
                    # A cleanup failure must not turn confirmed delivery into a failed send.
                    logger.warning("私聊恢复记录清理失败 (%s)", type(exc).__name__)
            return receipt

    async def close(self):
        self.closed = True
        self.response = self.scope = self.recovery = None


def conversation_for(context, target, core, delivery):
    return QqConversation(context, target, core, delivery)
