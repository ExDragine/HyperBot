"""The QQ group core and delivery port share a single authorized group turn."""

from dataclasses import replace

from hyperbot import Conflict, Denied
from nonebot import logger

from utils.agent_protocol import AgentResponse
from utils.agents.group_turn import GroupRun
from utils.message import sanitize_outgoing_text

from .group_channel import GroupChannel, decision_model
from .group_controls import manage
from .qq_conversation import QqConversation, advance


class GroupConversation(QqConversation):
    def __init__(self, context, target, core, delivery):
        self.channel = context.group_channel or GroupChannel(
            context.event,
            context.group_id,
            context.user_id,
            context.event_id,
            context.reply_seq,
            getattr(getattr(getattr(context.event, "data", None), "group_member", None), "role", None),
        )
        super().__init__(context, target, core, delivery, self.channel.access)
        self.agent = self.channel.agent
        if not context.group_channel:
            self.resources.push_async_callback(self.channel.close)
        self.review = self.approved = self.topic = None
        self.offered = False

    async def notice(self, text):
        return AgentResponse(text=await sanitize_outgoing_text(text) or "无法公开此内容。")

    async def route(self):
        ch = self.channel
        if not ch.decision:
            await ch.route(self.context.text, addressed=True)
        if ch.decision is None or ch.message is None:
            raise Denied("group message not routed")
        self.decision, self.message = ch.decision, ch.message
        if ch.command is not None and not ch.work:
            return await self.command(ch.command, await self.agent.state(self.access))
        if ch.decision.action == "silent":
            return AgentResponse(text="", status="silent", should_reply=False)
        try:
            self.topic = await self.agent.begin(self.access, ch.message, ch.decision)
        except Conflict:
            return AgentResponse(text="", status="silent", should_reply=False)
        if ch.consumed or (
            ch.decision.action == "supplement" and self.topic.background and self.topic.status == "queued"
        ):
            return AgentResponse(text="", status="silent", should_reply=False)
        if ch.decision.action == "offer":
            self.offered = True
            return await self.notice("需要我把这个问题整理成一份报告吗？引用这条消息回复“可以”就能开始。")
        if ch.decision.action == "task":
            return await self.start(self.topic)
        return await self.invoke(self.topic.id)

    def open_task(self, profile):
        from .group_tasks import engine

        return engine(self.channel, profile, self.run_harness, self.verify)

    async def verify(self, task):
        return self.review is not None and await self.review.verify(task)

    async def start(self, topic):
        ch = self.channel
        mode, objective = ch.work.groups() if ch.work else ("执行", self.context.text.strip() or "处理当前群聊输入")
        if self.decision.reason == "accepted":
            objective = topic.entries[0].text
        async with self.open_task((await self.agent.state(self.access)).profile) as runtime:
            try:
                task = await self.agent.submit(
                    self.access,
                    runtime,
                    topic.id,
                    ch.seq,
                    objective,
                    background=mode == "后台",
                    plan_first=mode == "规划",
                )
            except Conflict, Denied, ValueError:
                return await self.notice("此话题已有任务或内容不适合保存。请检查目标后再试。")
            return await self.execute(runtime, topic, task)

    async def _stop(self, runtime, t, key, op):
        from .private_tasks import TASK_STATES

        task = await (runtime.pause(self.access, key) if op == "暂停" else runtime.cancel(self.access, key))
        await self.agent.status(self.access, t.id, key, task.status)
        notice = f"群任务 {key} · {TASK_STATES[task.status]}"
        if task.status == "cancelled":
            from utils.agents.mcp_continuation import cancel_remote
            notice += await cancel_remote(runtime, self.access, key)
        return await self.notice(notice)

    async def control(self, state, op, key="", value=""):
        from .group_tasks import prompt
        from .private_tasks import TASK_STATES

        t = next((t for t in state.topics if t.task_id == key), None)
        if not t:
            raise KeyError(key)
        if op == "查看" and t.task_owner != self.access.identity.actor_id:
            return await self.notice(f"群任务 {key} · {TASK_STATES.get(t.status, t.status)}")
        if t.task_owner != self.access.identity.actor_id or t.state == "closed":
            raise Denied("owner only")
        async with self.open_task(state.profile) as runtime:
            task = await runtime.get(self.access, key)
            if op == "查看":
                return await self.notice(
                    prompt(task)
                    if task.status == "waiting"
                    else f"群任务 {key} · {TASK_STATES[task.status]} · {task.objective[:100]}"
                )
            if op in {"暂停", "取消"} or op == "回答" and value == "拒绝":
                return await self._stop(runtime, t, key, op)
            if t.state != "open":
                raise Denied("muted")
            if op == "回答":
                answers = dict(zip([q.id for q in task.questions], [v.strip() for v in value.split("|")], strict=True))
                task = await runtime.answer(self.access, key, answers)
            elif task.status not in {"running", "queued"}:
                task = await runtime.resume(self.access, key)
            if task.status == "waiting":
                return await self.notice(prompt(task))
            self.channel.decision = self.decision.model_copy(
                update={"topic_id": t.id, "matched": True, "action": "task"}
            )
            self.topic = await self.agent.begin(
                self.access, self.message.model_copy(update={"text": "发起人继续任务"}), self.channel.decision
            )
            return await self.execute(runtime, self.topic, task)

    async def execute(self, runtime, topic, task):
        await self.agent.status(self.access, topic.id, task.id, task.status)
        if task.delegated:
            from .group_worker import schedule

            await schedule(self.channel, self.context, topic.id, task)
            return await self.notice(f"已安排群后台任务 {task.id}，仅处理本话题公开文本。")
        from .group_tasks import GroupReview, settle

        self.review = GroupReview(self.channel, self.target)
        self.resources.push_async_callback(self.review.gate.supervisor.close)
        self.channel.start(self.context.admission)
        result = await advance(runtime, self.access, task.id)
        if result is None:
            return await self.notice(f"任务 {task.id} 尚未就绪。")
        if msg := await settle(self.channel, topic, result):
            return await self.notice(msg)
        if not self.review.gate.permit or not self.review.response:
            raise Denied("missing group review")
        self.approved = self.review
        return self.review.response

    async def run_task(self, turn):
        if self.review is None or self.topic is None:
            raise Denied("no active foreground task")
        await self.agent.status(self.access, self.topic.id, turn.task.id, "running")
        return await self.invoke(self.topic.id, turn)

    async def candidate(self, result):
        if self.review is None:
            raise Denied("missing group review")
        self.review.response = result
        return result

    def scoped_request(self, state):
        request = self.request
        if request is None:
            raise Denied("missing group request")
        if not self.context.group_channel or (
            "qq_session_context" not in request.current.metadata and len(state.topics) == 1
        ):
            return request
        # QQ history stores all personal and recent public turns. GroupContext supplies
        # the selected topic. Retain unassigned messages between this member's turns.
        meta = dict(request.current.metadata)
        if session := meta.get("qq_session_context"):
            assigned = {ref for t in state.topics for e in t.entries for ref in (e.id, *e.replies)}

            def free(name):
                return [r for r in session[name] if str(r.get("message_id")) not in assigned]

            meta["qq_session_context"] = {
                "own_messages": free("own_messages"),
                "group_background": free("group_background") if len(state.topics) < 2 else [],
                "replies_delivered_after_trigger": [],
            }
        return replace(request, history=(), current=replace(request.current, metadata=meta))

    async def invoke(self, topic_id, turn=None):
        extra = (
            {"objective": turn.task.objective, "answers": turn.task.answers, "plan": turn.row.get("plan", [])}
            if turn
            else None
        )
        capability = await self.agent.session(
            self.access,
            topic_id,
            current=None if turn else self.message,
            updates=self.channel.drain if turn else None,
            extra=extra,
        )
        state = capability.state
        if self.context.admission:
            topic = state.topic(topic_id)
            self.context.admission.sources |= (
                {e.id for e in topic.entries}
                | {r for e in topic.entries for r in e.replies}
                | {m.source for m in state.memory}
            )
        scope = GroupRun(
            self.context.user_id,
            self.context.group_id,
            capability,
            memory_store=self.channel.memory_store,
            harness=turn,
            decision_factory=decision_model if turn else None,
            addressed=self.message.addressed,
        )
        result = await self.invoke_core(scope, self.scoped_request(state))
        if turn and self.review:
            self.review.attempted = scope.attempted
            self.review.observations.extend(scope.observations)
        return result

    async def before_send(self):
        if self.topic:
            topic = (await self.agent.state(self.access)).topic(self.topic.id)
            if topic.state != "open":
                raise Denied("topic withdrawn")
        return self.approved.gate if self.approved else None

    async def delivered_receipt(self, receipt):
        if self.topic:
            try:
                await self.agent.delivered(
                    self.access,
                    self.topic.id,
                    self.channel.seq,
                    text=receipt.delivered_text or "",
                    references=[r.message_id for r in receipt.message_refs if r.conversation == self.target],
                    offered=self.offered,
                    proactive=self.decision.reason == "opportunity",
                )
            except Exception as exc:
                logger.warning("群话题回执索引失败，保留原投递结果 {}", type(exc).__name__)

    async def command(self, command, state):
        ch = self.channel
        try:
            op, *args = command.split(maxsplit=2) or [""]
            if op in {"查看", "继续", "回答", "暂停", "取消"}:
                return await self.control(state, op, *args)
            return await self.notice(await manage(ch, state))
        except Denied, Conflict, KeyError, ValueError:
            return await self.notice("没有权限、目标不存在或参数不合法。发送 /群助手 查看用法。")
