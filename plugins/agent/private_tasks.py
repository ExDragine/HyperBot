"""Owner-scoped task control. Only authenticated, direct QQ text may grant work."""

import json
import re
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from hyperbot import AccessContext, AdvancedHarness, AgentRun, Atlas, Conflict, Denied, Identity, SQLiteStore
from hyperbot.atlas.advanced import PLAN_APPROVAL
from hyperbot.atlas.followup import Rule, interpret
from hyperbot.atlas.models import budget_used
from hyperbot.core import digest
from pydantic_ai import Tool

from utils.configs import EnvConfig

from .private_learning import sensitive

DIRECTORY = Path("cache") / "hyperbot" / "private"
INDEX = digest("qq.private.scheduled.v1")
ZONE = timezone(timedelta(hours=8))
MEMBERS = ("document-agent", "analyst", "critic")
CONTROL = re.compile(r"^/(atlas|回答|通知|跟进)(?:\s+([\s\S]*))?$", re.IGNORECASE)
HELP = """Atlas 私聊任务
/atlas 执行 目标
/atlas 规划 目标
/atlas 后台 目标
/atlas 委托 联网,技能,协作,成果 目标
/atlas 轻量 纯文本目标
/atlas 定时 YYYY-MM-DD HH:MM 目标
/atlas 查看、暂停、继续、取消、删除 编号
本人发送 /atlas 继续 编号 可为受阻或暂停的普通任务开启新一轮模型和工具额度，保留原进度。
/回答 编号 答案
/跟进 明天上午9点 提醒内容
/跟进 完成、截止、退回 任务编号
/通知"""
FOLLOW_STATES = {
    "draft": "待确认",
    "active": "生效中",
    "paused": "已暂停",
    "expired": "已过期",
    "completed": "已完成",
    "withdrawn": "已撤销",
}
TASK_STATES = {
    "queued": "排队",
    "running": "执行中",
    "paused": "已暂停",
    "waiting": "待补答",
    "blocked": "待处理",
    "failed": "失败",
    "expired": "已过期",
    "completed": "已完成",
    "cancelled": "已取消",
}


def identity(bot, user):
    return AccessContext(identity=Identity(realm_id=f"qq:{bot}", actor_id=user), scope_id=f"private:{user}")


def task_store():
    return SQLiteStore(DIRECTORY)


def goal_effect(task):
    return (
        task.delegated and task.status == "waiting" and len(task.questions) == 1
        and task.questions[0].id.startswith("action_goal_effect_")
    )


def questions(task):
    if goal_effect(task):
        return (
            f"{task.questions[0].question}\n\n请在 5 分钟内直接回复“确认执行”或“拒绝”。"
            "如错过，可说“查看待确认的目标操作”。"
        )
    if len(task.questions) == 1 and task.questions[0].id.startswith("action_goal_"):
        return f"{task.questions[0].question}\n\n请在 5 分钟内直接回复“确认”或“拒绝”。"
    items = [f"{q.id} · {q.question}" + (f"（{' / '.join(q.options)}）" if q.options else "") for q in task.questions]
    example = (
        "批准"
        if task.questions[0].id == PLAN_APPROVAL or task.questions[0].id.startswith(("action_", "step_"))
        else "答案"
        if len(items) == 1
        else " | ".join(f"答案{i + 1}" for i in range(len(items)))
    )
    return "\n".join([f"任务 {task.id} 需要你补充", *items, f"/回答 {task.id} {example}"])


def resolve(items, prefix):
    if not re.fullmatch(r"[0-9a-f]{12}|[0-9a-f]{32}", prefix):
        raise ValueError("invalid ID")
    matches = [item for item in items if prefix and item["id"].startswith(prefix)]
    if len(matches) != 1:
        raise ValueError("unknown or ambiguous ID")
    return matches[0]


def parse_time(value):
    return datetime.strptime(value, "%Y-%m-%d %H:%M").replace(tzinfo=ZONE).timestamp()


def date(value):
    return datetime.fromtimestamp(value, ZONE).strftime("%Y-%m-%d %H:%M")


class PrivateAtlas(Atlas):
    """Format notifications from a committed task, never from a model's progress stream."""

    async def remember_review(self, turn, receipts):
        """Keep one bounded checkpoint in the leased task, separate from its collaboration history."""
        await turn.check()

        def save(state):
            row = turn.active(state)
            tools = row.get("harness_usage", {}).get("tools", 0)
            row["qq_review"] = {"code": "REVIEW_DENIED", "receipts": receipts, "tools": tools}

        await self._db(turn.a, save)

    async def task_budget(self, access, task):
        """Inspect just the owner's current task counters, without loading logs or tool results."""
        await self.guard(access, "inspect", task_id=task.id)
        row = (await self._db(access, item=task.id)).get("tasks", {}).get(task.id)
        if not row or row["task"]["revision"] != task.revision or not self._supports_budget_rounds(row):
            return None
        return {
            "renewable": not task.questions and (
                task.status in {"paused", "blocked"} or (task.status == "failed" and task.reason == "step budget")
            ),
            "has_effects": bool(row.get("effects") or row.get("pending") or row.get("deferred") or row.get("mcp")),
            "round": 1 + len(row.get("budget_rounds", [])),
            "requests": budget_used(row, "requests"),
            "tools": budget_used(row, "tools"),
            "total_tools": row.get("harness_usage", {}).get("tools", 0),
        }

    def _notice(self, s, task, status, body, due=0):
        state = s
        if status == "follow":
            body = f"跟进提醒 · {body}"
        elif status == "completed":
            body = f"后台任务 {task} 已完成\n{body}"
            key = state["tasks"][task].get("origin_goal")
            if key:
                goal = state["goals"][key]
                number = goal["links"][task]
                if state["tasks"][task].get("automatic"):
                    body = f"按长期目标授权自动执行 · {state['tasks'][task]['task']['objective'][:80]}\n{body}"
                body += (
                    f"\n\n「{goal['title']}」第 {number} 项待本人验收。\n"
                    f"核对成果和标准后，可以直接说“用这份成果验收第 {number} 项”。"
                )
        elif status == "waiting":
            from hyperbot.atlas.models import Task

            body = questions(Task.model_validate(state["tasks"][task]["task"]))
        else:
            body = f"后台任务 {task} {TASK_STATES.get(status, status)}。可发送 /atlas 查看 {task}。"
            row = state["tasks"][task]
            if row.get("automatic") and row.get("effects"):
                body += "\n该任务已尝试写入。请先核对目标操作的回执及实际结果，避免重复提交。"
        super()._notice(state, task, status, body, due)
        if status != "follow":
            state["messages"][-1]["revision"] = state["tasks"][task]["task"]["revision"]


def create_agent(storage, authorize, harness, verifier, *, foreground=False):
    return PrivateAtlas(
        storage=storage,
        authorize=authorize,
        harness=harness,
        advanced=AdvancedHarness(
            resolve_before_asking=True,
            token_limit=EnvConfig.PRIVATE_RUN_TOKEN_LIMIT or None,
            usd_limit=Decimal(str(EnvConfig.PRIVATE_RUN_USD_LIMIT)) if EnvConfig.PRIVATE_RUN_USD_LIMIT else None,
        ),
        verifier=verifier,
        members=dict.fromkeys(MEMBERS),
        # Atlas guards the whole step, including the foreground verifier. QQ
        # enforces the separate queue, execution and review deadlines inside it.
        timeout=EnvConfig.AGENT_JOB_TIMEOUT_SECONDS + (EnvConfig.PRIVATE_REVIEW_TIMEOUT_SECONDS if foreground else 0),
        daily_limit=EnvConfig.PRIVATE_DAILY_REQUEST_LIMIT,
        request_limit=EnvConfig.AGENT_MODEL_CALL_LIMIT,
        tool_limit=EnvConfig.AGENT_TOOL_CALL_LIMIT,
        model_version=digest(
            "qq-v1",
            EnvConfig.ADVAN_MODEL_PROVIDER,
            EnvConfig.ADVAN_MODEL,
            EnvConfig.BASIC_MODEL_PROVIDER,
            EnvConfig.BASIC_MODEL,
        ),
    )


class PrivateTasks:
    def __init__(self, access, storage, agent, request_id, *, direct_text=""):
        self.a, self.db, self.agent, self.id = access, storage, agent, request_id
        command = re.fullmatch(r"/atlas\s+继续 +(\S+)", direct_text, re.IGNORECASE)
        self.continue_target = command[1] if command else None
        self.durable = False
        self.reply_to = None
        self.grant = None
        self.confirmations = []

    async def register(self):
        bot = self.a.identity.realm_id.removeprefix("qq:")
        user = self.a.identity.actor_id
        await self.db.task_state(INDEX, lambda state: state.update({self.a.owner: [bot, user, time.time()]}))

    def tools(self):
        return (
            Tool(self.propose_background, sequential=True),
            Tool(self.propose_followup, sequential=True),
            Tool(self.private_task_status, sequential=True),
        )

    async def private_task_status(self, task_id: str = "") -> str:
        """Read this user's task progress on request. Omit task_id for the latest tasks."""
        if task_id and not re.fullmatch(r"[a-f0-9]{16}", task_id):
            return "任务编号不正确。"

        async def status(arguments, key):
            tasks = await self.agent.list(self.a)
            items = [t for t in tasks if not arguments["id"] or t.id == arguments["id"]]
            lines = [
                f"{t.id} {TASK_STATES[t.status]} {len(t.notes)}/{len(t.steps)} 步 {t.objective[:55]}"
                for t in items[-15:]
            ]
            return {"key": key, "status": "succeeded", "summary": "\n".join(lines) or "暂无匹配任务。"}

        # Only this read is available to the coordinator. Never persist a second task history.
        async with Atlas(authorize=self.agent.authorize, mode="suggest", tools={"status": status}) as reader:
            result = await reader.report(
                self.a,
                self.id,
                self.a.owner,
                decision={
                    "decision": "run",
                    "reason": "inspect private task progress",
                    "action": {
                        "kind": "read",
                        "tool": "status",
                        "arguments": {"id": task_id},
                        "reason": "status only",
                    },
                },
            )
            return result["receipt"]["summary"]

    async def propose_background(self, objective: str, at: str = "", scopes: list[str] | None = None) -> str:
        """Draft an offline text task for user confirmation. Optional Beijing time YYYY-MM-DD HH:MM."""
        if not objective.strip() or sensitive(objective) or len(objective) > 4096 or len(self.confirmations) >= 3:
            raise ValueError("invalid proposal")
        due = parse_time(at) if at else None
        if due and due <= time.time():
            raise ValueError("past time")
        from .private_execution import parse_scopes

        scopes = parse_scopes(",".join(scopes)) if scopes else []
        key = digest(self.id, objective, due, scopes)[:16]
        expires = time.time() + 600

        def save(state):
            drafts = state.setdefault("private_drafts", {})
            for item in list(drafts):
                if drafts[item]["expires"] <= time.time():
                    del drafts[item]
            drafts[key] = {"scopes": scopes, "objective": objective, "due": due, "expires": expires}

        await self.db.task_state(self.a.owner, save)
        when = date(due) if due else "确认后"
        scope_label = "授权 " + ", ".join(scopes) if scopes else "限文本分析"
        text = (
            f"后台任务草案（{when}执行，{scope_label}，24 小时有效）\n{objective}\n10 分钟内发送 /atlas 确认 {key}"
        )
        self.confirmations.append(text)
        return text

    async def propose_followup(self, text: str) -> str:
        """Draft a private reminder. Include a specific Beijing date and time in the text."""
        if len(self.confirmations) >= 3 or sensitive(text) or len(text) > 1000:
            raise ValueError("invalid reminder")
        rule = interpret(text, time.time())
        if isinstance(rule, dict):
            return rule["question"]
        if rule.kind != "once" or rule.due <= time.time():
            raise ValueError("use a future reminder")
        result = await self._preview(rule)
        self.confirmations.append(result)
        return result

    async def _schedule(self, key, objective, due=None, *, scopes=(), economy=False):
        if not objective.strip() or sensitive(objective):
            raise ValueError("objective required")
        now = time.time()
        if due is not None and due <= now:
            return "定时时间已过，请使用北京时间 YYYY-MM-DD HH:MM。"
        await self.register()
        self.grant = key
        task = await self.agent.submit(
            self.a,
            key,
            objective,
            run=AgentRun(origin="background", scopes=list(scopes), economy=economy),
            delegated=True,
            due=due,
            deadline=(due or now) + 86400,
            notify="all",
        )
        label = "授权 " + ", ".join(scopes) if scopes else "仅处理给定文本"
        return f"已安排后台任务 {task.id}，{date(task.due)} 起执行。{label}，24 小时后授权到期。"

    async def _confirm(self, key):
        data = await self.db.task_state(self.a.owner)
        draft = data["private_drafts"][key]
        if draft["expires"] <= time.time():
            return "草案已过期，请重新创建。"
        result = await self._schedule(key, draft["objective"], draft["due"], scopes=draft.get("scopes", []))
        await self.db.task_state(self.a.owner, lambda s: s["private_drafts"].pop(key, None))
        return result

    async def _preview(self, rule, replace=None):
        draft = await self.agent.preview(self.a, self.a.owner, rule, replace=replace)
        label = f"替换跟进 {replace[:12]}" if replace else "跟进草案"
        return f"{label} · {rule.label}（{date(rule.due)} 起）\n10 分钟内发送 /跟进 确认 {draft['id'][:12]}"

    async def _replace(self, rows, args):
        key, text = args.split(maxsplit=1)
        row = resolve(rows, key)
        if row["status"] not in {"active", "paused"}:
            raise Conflict("follow-up inactive")
        rule = interpret(text, time.time())
        if isinstance(rule, dict) or rule.kind != "once" or rule.due <= time.time():
            return "请提供未来的时间和提醒内容。"
        return await self._preview(rule, replace=row["id"])

    async def _follow(self, args):
        rows = await self.agent.followups(self.a)
        if not args or args == "列表":
            return (
                "\n".join(f"{r['id'][:12]} {FOLLOW_STATES[r['status']]} {r['rule']['label']}" for r in rows[-15:])
                or "暂无跟进。"
            )
        op, _, key = args.partition(" ")
        if op == "修改":
            return await self._replace(rows, key)
        if op in {"暂停", "继续", "撤销", "确认"}:
            row = resolve(rows, key.strip())
            if op in {"确认", "继续"}:
                await self.register()
            if op == "确认":
                await self.agent.confirm(self.a, self.a.owner, row["id"], row["signature"])
            else:
                await self.agent.revise(self.a, row["id"], {"暂停": "pause", "继续": "resume", "撤销": "withdraw"}[op])
            return f"已{op}跟进 {row['id'][:12]}。"
        if op in {"完成", "截止", "退回"}:
            task = await self.agent.get(self.a, key.strip())
            if op == "截止" and not task.deadline:
                return "该任务没有截止时间。"
            rule = Rule(
                kind={"完成": "watch", "截止": "deadline", "退回": "review"}[op],
                target=task.id,
                label=f"任务 {task.id} {op}",
                due=time.time(),
                interval=30,
                until=max(time.time(), task.deadline or time.time()) + 86400,
            )
            return await self._preview(rule)
        result = await self.agent.chat(self.a, self.a.owner, args)
        if "question" in result:
            return f"{result['question']}，发送 /跟进 时间 继续。"
        if result["rule"]["due"] <= time.time() or result["rule"]["kind"] != "once":
            await self.agent.revise(self.a, result["id"], "withdraw")
            return "请指定未来的提醒时间，条件跟进请使用任务编号。"
        return f"跟进草案 · {result['rule']['label']}（{date(result['rule']['due'])}）\n10 分钟内发送 /跟进 确认 {result['id'][:12]}"

    async def _inbox(self, args):
        rows = await self.agent.messages(self.a)
        if args.startswith(("已读 ", "查看 ")):
            row = resolve(rows, args.split(maxsplit=1)[1])
            await self.agent.mark_read(self.a, row["id"])
            return row["body"]
        return (
            "\n".join(f"{r['id'][:12]} {'已读' if r['read'] else '未读'} {r['body'][:60]}" for r in rows[-15:])
            or "暂无通知。"
        )

    async def _answer(self, task, answers):
        if task.status != "waiting" or not task.questions:
            raise ValueError("no questions")
        values = [v.strip() for v in answers.split("|")] if len(task.questions) > 1 else [answers.strip()]
        if len(values) != len(task.questions) or not all(values):
            return questions(task)
        if task.questions[0].id == PLAN_APPROVAL or task.questions[0].id.startswith(("action_", "step_")):
            if values == ["拒绝"]:
                await self.agent.cancel(self.a, task.id)
                if goal_effect(task):
                    return "已拒绝这次操作并取消该自动任务。"
                if task.questions[0].id.startswith("action_goal_"):
                    return "已取消本次目标操作。"
                from utils.agents.mcp_continuation import cancel_remote

                notice = "已拒绝计划并取消任务。" if task.questions[0].id == PLAN_APPROVAL else "已拒绝操作并取消任务。"
                return notice + await cancel_remote(self.agent, self.a, task.id)
            if task.questions[0].id.startswith("action_goal_") and task != self.reply_to:
                return "这次确认没有对应的上一条目标预览，请重新说明想做的变更。"
            if values != ["批准"]:
                return questions(task)
        return await self.agent.answer(self.a, task.id, dict(zip((q.id for q in task.questions), values, strict=True)))

    @staticmethod
    def failure_notice(task):
        if task.reason == "start budget":
            return "后台任务已达到启动次数上限，无法继续。请先核对已执行的操作，再安排剩余工作。"
        return "任务已失败，无法继续。请先核对已执行的操作，再安排剩余工作。"

    async def _continue(self, task):
        if task.status == "waiting":
            return questions(task)
        if not task.delegated and task.status in {"queued", "running"}:
            # A process restart can leave a foreground lease behind. tick enforces expiry.
            if task.due > time.time():
                return f"稍后再发送 /atlas 继续 {task.id}。"
            return task
        budget = await self.agent.task_budget(self.a, task)
        if budget and budget["renewable"]:
            if self.continue_target == task.id:
                return await self.agent.resume(self.a, task.id, renewal_id=self.id, expected_revision=task.revision)
            if task.status == "failed" or budget["requests"] >= self.agent.request_limit or budget["tools"] >= self.agent.tool_limit:
                return f"本轮额度已用完。请本人发送 /atlas 继续 {task.id} 开启新一轮额度。"
        elif task.status == "failed":
            return self.failure_notice(task)
        return await self.agent.resume(self.a, task.id)

    async def _resume(self, task, answers=None):
        task = await self._answer(task, answers) if answers is not None else await self._continue(task)
        if isinstance(task, str):
            return task
        if task.status == "waiting":
            return questions(task)
        if task.delegated:
            await self.register()
            return f"后台任务 {task.id} 已重新排队。"
        self.durable = True
        self.id = task.id
        return None

    async def _delegated(self, op, value):
        from .private_execution import parse_scopes

        scopes = []
        if op == "委托":
            names, value = value.split(maxsplit=1)
            scopes = parse_scopes(names)
        return await self._schedule(self.id, value, scopes=scopes, economy=op == "轻量")

    async def _manage(self, args):
        op, _, value = args.partition(" ")
        value = value.strip()
        if op == "帮助":
            return HELP
        if not op or op == "列表":
            tasks = await self.agent.list(self.a)
            return "\n".join(f"{t.id} {TASK_STATES[t.status]} {t.objective[:55]}" for t in tasks[-15:]) or HELP
        if op in {"后台", "委托", "轻量"}:
            return await self._delegated(op, value)
        if op == "定时":
            day, clock, objective = value.split(maxsplit=2)
            return await self._schedule(self.id, objective, parse_time(f"{day} {clock}"))
        if op == "确认":
            return await self._confirm(value)
        if op in {"执行", "规划"} and value:
            await self.agent.submit(
                self.a,
                self.id,
                value,
                notify="none",
                run=AgentRun(origin="chat"),
                context={"plan_first": op == "规划", "private_autopilot": True},
            )
            self.durable = True
            return None
        task = await self.agent.get(self.a, value)
        if op == "继续":
            return await self._resume(task)
        if op in {"暂停", "取消", "删除"}:
            return await self._control(op, task)
        if op == "查看":
            return await self._details(task)
        return HELP

    async def _control(self, op, task):
        await {"暂停": self.agent.pause, "取消": self.agent.cancel, "删除": self.agent.remove}[op](self.a, task.id)
        notice = f"已{op}任务 {task.id}。"
        if op == "取消":
            from utils.agents.mcp_continuation import cancel_remote
            notice += await cancel_remote(self.agent, self.a, task.id)
        return notice

    async def _details(self, task):
        if task.questions:
            return questions(task)
        plan = "\n".join(task.steps)
        body = task.result or ""
        if body and not task.delegated:
            body = json.loads(body)["text"]
        budget = await self.agent.task_budget(self.a, task)
        lines = [f"{task.id} · {TASK_STATES[task.status]}", task.objective, plan]
        if budget:
            lines.append(
                f"第 {budget['round']} 轮 · 模型 {budget['requests']}/{self.agent.request_limit}，"
                f"工具 {budget['tools']}/{self.agent.tool_limit} · 累计模型 {task.calls}，工具 {budget['total_tools']}"
            )
        if budget and budget["renewable"]:
            lines.append(f"本人发送 /atlas 继续 {task.id} 可保留进度并开启新一轮额度。")
        elif task.status == "failed":
            lines.append(self.failure_notice(task))
        return "\n".join(line for line in [*lines, body] if line)

    async def command(self, match):
        kind, args = match[1], (match[2] or "").strip()
        try:
            if kind == "跟进":
                return await self._follow(args)
            if kind == "通知":
                return await self._inbox(args)
            if kind == "回答":
                key, _, answers = args.partition(" ")
                task = await self.agent.get(self.a, key)
                if self.reply_to and self.reply_to != task:
                    return "问题已变更，请查看任务后再补答。"
                return await self._resume(task, answers)
            return await self._manage(args)
        except KeyError, ValueError, Conflict, Denied, IndexError:
            return "任务编号、参数或当前状态不支持此操作。发送 /atlas 查看自己的任务。"
