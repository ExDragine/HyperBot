"""Durable, text-only group work. No personal sessions, QQ tools or inherited credentials."""

import time
from datetime import UTC, datetime

from hyperbot import Denied, SQLiteStore, Unconfirmed
from hyperbot.core import canonical, digest
from nonebot import get_bot, logger

from utils.agent_protocol import AgentResponse, ChatMessage, DeliveryReceipt, DeliveryStatus, MessageRef
from utils.agents import conversation_workspace_key, run_serialized
from utils.configs import EnvConfig
from utils.llm_factory import create_agent_model
from utils.message import sanitize_outgoing_text

from . import group_channel
from .adapters.qq import QqHistoryStore, QqMessageAdapter
from .gateway import _message_gateway_blocked_by_access_policy
from .group_channel import GroupAccount
from .group_tasks import GroupReview, engine, settle
from .qq_review import envelope

INDEX = digest("qq.group.background.v1")


async def schedule(channel, context, topic, task):
    row = {
        "bot": str(context.event.self_id),
        "group": context.group_id,
        "user": context.user_id,
        "topic": topic,
        "source": channel.seq,
        "message": context.message_id,
        "deadline": task.deadline,
        "revision": task.revision,
    }
    await channel.store.apply("groups", INDEX, lambda s: s.update({task.id: row}))


class Worker:
    def __init__(self, account, task_id, row, database, bot):
        self.account, self.a = account, account.access
        self.id, self.row, self.db, self.bot = task_id, row, database, bot
        self.target = QqMessageAdapter(row["bot"]).conversation(group_id=row["group"], user_id=row["user"])
        self.review = GroupReview(account, self.target)

    async def permitted(self):
        r = self.row
        if (
            not EnvConfig.AGENT_MODULE_ENABLED
            or str(self.bot.self_id) != r["bot"]
            or _message_gateway_blocked_by_access_policy(r["group"], int(r["user"]))
            or time.time() >= r["deadline"]
        ):
            return False
        if r["message"] is not None and not await self.db.qq_lifecycle.permits(
            int(r["bot"]), r["group"], int(r["user"]), r["message"], int(r["source"])
        ):
            return False
        member = await self.bot.get_group_member_info(group_id=r["group"], user_id=int(r["user"]), no_cache=True)
        return str(getattr(member, "user_id", "")) == r["user"]

    async def run_harness(self, turn):
        if not turn.task.delegated:
            raise Denied("background grant required")
        await self.account.agent.status(self.a, self.row["topic"], self.id, "running")
        session = await self.account.agent.session(self.a, self.row["topic"])
        model = create_agent_model(
            model=EnvConfig.ADVAN_MODEL,
            provider=EnvConfig.ADVAN_MODEL_PROVIDER,
            hosted_web=False,
            max_retries=0,
            timeout=EnvConfig.AGENT_LLM_TIMEOUT_SECONDS,
        )
        result = await turn.run_agent(
            model,
            canonical({"objective": turn.task.objective, "answers": turn.task.answers}),
            instructions="只处理本话题公开文字，可用计划和隔离计算。无网络、文件或平台权限。优先从话题和公开补充中核对缺失信息，不引用私聊。只输出最终公开结果。",
            capabilities=[session],
            conversation=session.conversation,
            deps=None,
        )
        if turn.questions:
            return None
        text = await sanitize_outgoing_text(result.output)
        if not text:
            raise Denied("empty candidate")
        self.review.response = AgentResponse(text=f"群任务 {self.id}\n{text}")
        return envelope(self.target, self.review.response)

    async def send(self, target, response):
        state = await self.account.agent.state(self.a)
        topic = state.topic(self.row["topic"])
        if target != self.target or topic.task_id != self.id or topic.state != "open" or not await self.permitted():
            raise Denied("withdrawn group job")

        # A missing response from QQ cannot distinguish a lost acknowledgement from a lost send.
        def claim(s):
            if s.get(self.id) != self.row:
                raise Denied("stale notification")
            del s[self.id]

        await self.account.store.apply("groups", INDEX, claim)
        result = await self.bot.send_group_message(group_id=self.row["group"], message=response.text)
        seq = getattr(result, "message_seq", None)
        if seq is None:
            raise Unconfirmed(self.id)
        try:
            await QqHistoryStore(database=self.db).append(
                ChatMessage(
                    role="assistant",
                    content=response.text,
                    message_id=str(seq),
                    conversation=target,
                    created_at=datetime.now(UTC),
                )
            )
            await self.account.agent.delivered(
                self.a, topic.id, self.row["source"], text=response.text, references=[str(seq)]
            )
        except Exception as exc:
            logger.warning("群任务已投递，历史索引失败 {}", type(exc).__name__)
        return DeliveryReceipt(
            DeliveryStatus.DELIVERED, (MessageRef("qq", target, str(seq)),), delivered_text=response.text
        )

    async def run(self):
        state = await self.account.agent.state(self.a)
        topic = next((t for t in state.topics if t.id == self.row["topic"]), None)
        if not topic or topic.task_id != self.id or topic.state == "closed" or not topic.active:
            return True
        if topic.state == "muted" or topic.status == "paused":
            return False
        if not await self.permitted():
            await self.account.agent.status(self.a, topic.id, self.id, "cancelled")
            return True
        async with engine(self.account, state.profile, self.run_harness, self.review.verify) as runtime:
            task = await runtime.tick(self.a, self.id)
        if not task:
            current = await self.account.agent.state(self.a)
            return not current.topic(topic.id).active
        if task.status == "queued":
            await self.account.agent.status(self.a, topic.id, self.id, "queued")
            return False
        notice = await settle(self.account, topic, task)

        async def deliver():
            if notice:
                return await self.send(
                    self.target, AgentResponse(text=await sanitize_outgoing_text(notice) or "群任务已暂停。")
                )
            return await self.review.send(self, self.target, self.review.response)

        key = conversation_workspace_key(self.row["user"], self.row["group"])
        await run_serialized(f"delivery:{key}", deliver)
        return True


async def poll_groups(database):
    async with SQLiteStore(group_channel.DIRECTORY) as store:
        for key, row in (await store.apply("groups", INDEX)).items():
            try:
                bot = get_bot(row["bot"])
                account = GroupAccount(row["bot"], row["group"], row["user"])
                worker = Worker(account, key, row, database, bot)
                async with account.store, worker.review.supervisor:
                    done = await worker.run()
                if done:
                    await store.apply(
                        "groups", INDEX, lambda s, k=key, r=row: s.pop(k, None) if s.get(k) == r else None
                    )
            except Exception as exc:
                logger.warning("群后台任务未完成 {}", type(exc).__name__)
