"""A single authenticated QQ foreground turn and its matching delivery."""

import re

from utils.agent_protocol import AgentResponse
from utils.agents.group_turn import GroupRun
from utils.agents.private_turn import PrivateChatRun
from utils.agents.qq_turn import bind_turn, current_turn
from utils.agents.runtime import conversation_workspace_key
from utils.configs import EnvConfig
from utils.llm_factory import create_agent_model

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


class QqConversation:
    def __init__(self, context, target, core, delivery):
        self.context, self.target = context, target
        self.core, self.delivery = core, delivery
        self.scope = self.response = None
        self.closed = self.sent = False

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
            self.scope = PrivateChatRun(actor, decision_factory=decision_model, input_text=ctx.text)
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
            return await self.delivery.send(target, response)

    async def close(self):
        self.closed = True
        self.response = self.scope = None


def conversation_for(context, target, core, delivery):
    return QqConversation(context, target, core, delivery)
