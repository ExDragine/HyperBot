"""Typed goal tools for the owner's foreground QQ agent. Atlas resumes exact approved calls."""

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date
from functools import partial
from typing import Annotated, Literal

from hyperbot import Conflict, Denied, Stale
from hyperbot.atlas.models import Question, terminal
from hyperbot.core import Key, Model, Text, canonical, digest
from hyperbot.goal_events import GoalWatch
from hyperbot.goal_learning import GoalFeedback, observations
from hyperbot.goals import GoalPlan, ReviewSchedule
from hyperbot.portfolio import PortfolioPolicy
from pydantic import Field
from pydantic_ai import ModelRetry, RunContext, Tool
from pydantic_ai.exceptions import ApprovalRequired
from pydantic_core import to_jsonable_python

from .private_goals import (
    STATES,
    WEEK,
    Unavailable,
    _excerpt,
    _history,
    _summary,
    check_method,
    compose_method,
    evaluate_goal,
    learning_summary,
)
from .private_learning import safe_feedback, sensitive
from .private_routines import clock, parse_minutes
from .private_tasks import TASK_STATES
from .private_tasks import date as local_time

_scope: ContextVar[tuple[object, str, str | None] | None] = ContextVar("private_goal_tool", default=None)


class Create(Model):
    operation: Literal["create"]
    title: Text = Field(max_length=300)
    plan: GoalPlan
    target_date: str | None = Field(default=None, description="Optional YYYY-MM-DD")


class Target(Model):
    goal_id: Key = Field(description="Owner's goal id or unique title from private_goal_status")


class Lifecycle(Target):
    operation: Literal["confirm", "pause", "resume", "complete", "delete"]


class Schedule(Target):
    operation: Literal["schedule"]
    at: str | None = Field(description="Beijing HH:MM, or null to turn recurring reviews off")
    weekday: int | None = Field(default=None, ge=1, le=7, description="Monday=1, Sunday=7. Omit for daily.")


class Watch(Target):
    operation: Literal["watch"]
    topics: list[Key] | None = Field(
        max_length=8,
        description="Full list of hook names. [] for linked tasks and owner updates only, null to disable.",
    )


class Update(Target):
    operation: Literal["update"]
    text: Text = Field(max_length=600, description="Only the owner's new facts about the goal")


class Evidence(Target):
    operation: Literal["link", "accept"]
    task_id: str = Field(pattern=r"^[0-9a-f]{16}$")


class Execute(Target):
    operation: Literal["execute"]
    offer_id: str = Field(pattern=r"^[0-9a-f]{16}$", description="Exact preview id from review_private_goal")


class Allocate(Model):
    operation: Literal["allocate"]
    policy: PortfolioPolicy = Field(
        description="Replace the owner's complete portfolio. Explicit opt-in only. Zero daily_tasks means priority advice only."
    )


class Revoke(Model):
    operation: Literal["revoke"]


class Feedback(Target):
    operation: Literal["feedback"]
    task_id: str = Field(pattern=r"^[0-9a-f]{16}$")
    value: GoalFeedback | None = Field(description="Owner's explicit evaluation, or null to remove it")


class Adapt(Target):
    operation: Literal["adapt"]
    enabled: bool


class SkillDecision(Model):
    operation: Literal["activate_skill", "remove_skill"]
    skill_id: str = Field(pattern=r"^[0-9a-f]{16}$")


Change = Annotated[
    Create
    | Lifecycle
    | Schedule
    | Watch
    | Update
    | Evidence
    | Execute
    | Allocate
    | Revoke
    | Feedback
    | Adapt
    | SkillDecision,
    Field(discriminator="operation"),
]


def _criteria(plan):
    return "\n".join(f"{i}. {m.name} · {m.criterion}" for i, m in enumerate(plan.milestones, 1))


def _lifecycle(goal, tasks, operation):
    if operation == "delete" and all(t.status in terminal for t in tasks.values()):
        return "删除这个目标及其复盘记录，保留原任务。由此目标提炼的技能也会失效。"
    if operation == "confirm" and goal.status == "draft":
        return "启用目标，逐项验收以下标准\n" + _criteria(goal.plan)
    if operation == "complete" and goal.status == "active" and goal.ready:
        return "全部标准已验收，将目标标记为完成。"
    if operation == "pause" and goal.status == "active":
        return "暂停目标复盘和由该目标派发的在办任务。"
    if operation == "resume" and goal.status == "paused":
        return "恢复目标及随目标暂停的复盘和任务。"
    raise Conflict("目标当前状态不支持此操作，请先核对进展。")


def _schedule(change):
    if change.at is None:
        if change.weekday is not None:
            raise ValueError("unexpected weekday")
        return "关闭定期复盘。", None
    weekday = change.weekday - 1 if change.weekday else None
    spec = ReviewSchedule(at=parse_minutes(change.at), weekday=weekday)
    cycle = "每天" if weekday is None else f"每周{WEEK[weekday]}"
    return f"北京时间{cycle} {clock(spec.at)} 自动调用模型复盘，仅提建议。", spec


def _schedule_info(goal):
    timer = goal.schedule
    if not timer:
        return None
    return {
        "at": clock(timer.at),
        "weekday": timer.weekday + 1 if timer.weekday is not None else None,
        "next_beijing": local_time(timer.due) if goal.status == "active" else None,
    }


def _watch(change):
    if change.topics is None:
        return "关闭事件感知并清空待处理事件。", None
    topics = GoalWatch(topics=["hook." + t.removeprefix("hook.") for t in change.topics]).topics
    sources = "、".join(["关联任务", "本人更新", *topics])
    return f"将事件来源设为{sources}，变化时自动调用模型调整近期计划。", topics


def _approval(ctx, turn, change, binding, preview, now):
    """Pydantic AI replays only the original tool call. Also pin the resolved resources and visible text."""
    if not ctx.tool_call_approved:
        if not turn.single_call:
            raise ModelRetry("单独调用 manage_private_goal，每次只申请一项变更。")
        until = int(now + 300)
    else:
        pending = turn.row.get("deferred") or {}
        if (
            not pending.get("approval")
            or pending["id"] != ctx.tool_call_id
            or pending["name"] != ctx.tool_name
            or not pending["keys"][0].startswith("action_goal_")
        ):
            raise Stale("unknown approval")
        until = int(pending["keys"][0].split("_")[2])
    signature = digest(turn.a.owner, turn.task.id, ctx.tool_call_id, change.model_dump(), binding, preview, until)
    key = f"action_goal_{until}_{signature[:24]}"
    if ctx.tool_call_approved:
        if now >= until or pending["keys"] != [key] or turn.task.answers.get(key) != "批准":
            raise Stale("expired or changed goal decision")
        return
    question = Question(id=key, question=preview, options=["批准", "拒绝"])
    raise ApprovalRequired(metadata={"hyperbot_questions": [question.model_dump()]})


class GoalTools:
    def __init__(self, controls):
        self.controls = controls
        self.tasks = controls.tasks
        self.a = controls.a
        self.manager = controls.manager

    def tools(self, turn, authored):
        self.turn = turn
        status = Tool(self.private_goal_status, sequential=True)
        if not authored:
            return (status,)
        return (
            status,
            Tool(self.review_private_goal, sequential=True),
            Tool(self.manage_private_goal, sequential=True),
        )

    @contextmanager
    def _access(self, mode, grant=None):
        token = _scope.set((self, mode, grant))
        try:
            yield
        finally:
            _scope.reset(token)

    def permits(self, action, details):
        scope = _scope.get()
        if not scope or scope[0] is not self:
            return False
        _, mode, grant = scope
        if action == "inspect":
            return True
        if action == "portfolio_manage":
            return mode == "apply"
        if action == "goal_manage":
            return mode == "apply" or (
                mode == "review" and details.get("operation") in {"review", "choose", "distill"}
            )
        return bool(grant and action in {"grant", "submit"} and details.get("task_id") == grant)

    async def _resolve(self, ref):
        items = await self.manager.list(self.a)
        matches = [g for g in items if g.id == ref] or [g for g in items if g.title == ref]
        if not matches:
            matches = [g for g in items if ref.casefold() in g.title.casefold()]
        if len(matches) != 1:
            raise Conflict("无法唯一定位目标，请按标题向本人澄清。")
        return await self.manager.view(self.a, matches[0].id)

    async def private_goal_status(
        self,
        goal_id: str = "",
        view: Literal["summary", "progress", "plan", "history", "portfolio", "learning", "skills"] = "summary",
    ) -> str:
        """Read goals by ID or unique title. Use portfolio for cross-goal priority, budget, limits and automatic task history."""
        if view == "skills":
            with self._access("read"):
                return canonical(await self.tasks.agent.goal_skills.catalog(self.a))
        if view == "portfolio":
            with self._access("read"):
                data = await self.tasks.agent.portfolio.view(self.a)
            if data["expires"]:
                data["expires_beijing"] = local_time(data["expires"])
            return canonical(data)
        if not goal_id and view == "summary":
            return await self.controls.private_goal_status()
        with self._access("read"):
            try:
                goal, tasks = await self._resolve(goal_id)
            except Conflict, KeyError:
                return "请先查询目标列表，按标题澄清具体目标。"
        if view == "history":
            return _history(goal)
        if view == "learning":
            return canonical(
                {
                    "enabled": goal.adaptive,
                    "insights": learning_summary(goal),
                    "feedback": {k: v.model_dump() for k, v in goal.feedback.items() if safe_feedback(v.note)},
                }
            )
        report = goal.latest(tasks)
        data = {
            "id": goal.id,
            "title": goal.title,
            "status": STATES[goal.status],
            "target_date": goal.target_date,
            "milestones": goal.plan.milestones,
            "accepted": goal.accepted,
            "current": None if goal.ready else goal.current,
            "applicable_skills": list(goal.skills.values()),
            "version": goal.revision,
            "review": report.review if report else None,
            "topics": goal.watch.topics if goal.watch else None,
            "pending_changes": len(goal.events),
            "schedule": _schedule_info(goal),
        }
        if goal.offer and goal.offer.expires > self.manager.clock() and goal.offer.snapshot == goal.snapshot(tasks):
            data["offer"] = goal.offer.model_dump(exclude={"snapshot"})
        if view == "progress":
            data["tasks"] = [
                {
                    "id": t.id,
                    "milestone": goal.links[t.id],
                    "status": t.status,
                    "objective": t.objective[:200],
                    "excerpt": _excerpt(t),
                    "read_sources": list(observations(t)),
                }
                for t in sorted(tasks.values(), key=lambda t: t.due, reverse=True)[:8]
            ]
        return canonical(to_jsonable_python(data))

    async def review_private_goal(
        self,
        goal_id: str,
        mode: Literal["review", "next_step", "preview", "distill"] = "review",
        version: int | None = None,
        candidate: int | None = None,
        sources: list[str] | None = None,
    ) -> str:
        """Review a goal, preview an offline candidate, or distill 1-4 verified source task IDs into an inactive skill. Never executes actions."""
        with self._access("review"):
            try:
                goal, tasks = await self._resolve(goal_id)
                if mode == "distill":
                    if not sources or len(sources) > 4 or sources[0] not in tasks:
                        raise Conflict("select a verified source from this goal")
                    draft = await self.tasks.agent.goal_skills.propose(
                        self.a, sources, compose=compose_method, verify=check_method
                    )
                    return canonical(draft)
                if sources is not None:
                    raise Conflict("only distillation uses sources")
                if mode == "preview":
                    if not version or not candidate:
                        return "先读取当前计划，提供原版本和候选序号。"
                    await self.manager.choose(self.a, goal.id, version, candidate)
                else:
                    if version is not None or candidate is not None:
                        return "选择候选请用 preview。"
                    await self.manager.review(self.a, goal.id, evaluate_goal, reuse=mode == "next_step")
                return await self.private_goal_status(goal.id, "plan")
            except Stale, Conflict, KeyError, ValueError, Denied, Unavailable:
                if mode == "distill":
                    return "技能提炼未通过。请核对成果是否已验证、获本人认可且流程一致，或查看已有技能。未启用任何新技能。"
                return "未生成建议，请重新核对目标状态、计划版本和候选，必要时向本人澄清。"

    async def _create(self, change):
        draft = await self.manager.draft(self.a, change.title, change.plan, target_date=change.target_date)
        return await self.manager.manage(self.a, draft.id, "confirm")

    async def _evidence(self, goal, tasks, change, expected):
        task = await self.tasks.agent.get(self.a, change.task_id)
        label = f"{TASK_STATES[task.status]} · {task.objective[:200]}（{task.id}）"
        if change.operation == "link" and task.id not in tasks:
            return f"将任务关联至第 {goal.current} 项\n{label}", partial(
                self.manager.link, self.a, goal.id, task.id, expected=expected
            )
        if (
            change.operation == "accept"
            and goal.links.get(task.id) == goal.current
            and task.status == "completed"
            and task.result
            and all(t.status in terminal for t in tasks.values())
        ):
            criterion = goal.plan.milestones[goal.current - 1].criterion
            return f"用以下成果验收第 {goal.current} 项「{criterion}」\n{label}\n{_excerpt(task)}", partial(
                self.manager.accept, self.a, goal.id, goal.current, task.id, expected=expected
            )
        raise Conflict("请先核对关联任务及验收标准。")

    async def _portfolio(self, change):
        from .private_goal_execution import describe_resources

        portfolio = self.tasks.agent.portfolio
        if isinstance(change, Revoke):
            binding, _ = await portfolio.preview(self.a, None)
            return (
                "撤销所有长期目标的自主执行授权并停止尚未完成的自动任务，保留本人单独安排的任务。",
                binding,
                partial(portfolio.configure, self.a, None, expected=binding),
            )
        items = []
        for item in change.policy.allocations:
            goal, _ = await self._resolve(item.goal_id)
            items.append(item.model_copy(update={"goal_id": goal.id}))
        policy = PortfolioPolicy.model_validate({**change.policy.model_dump(), "allocations": items})
        bindings = {}
        resources = {
            item.goal_id: await describe_resources(self.a, item.resources, bindings)
            for item in items
            if item.resources
        }
        binding, goals = await portfolio.preview(self.a, policy, bindings=bindings)
        lines = [f"替换全部目标分配方案，有效 {policy.days} 天。原授权下未完成的自动任务会停止。"]
        for item, goal in zip(items, goals, strict=True):
            scope = f"每天最多 {item.daily_tasks} 项" if item.daily_tasks else "仅建议"
            criterion = goal.plan.milestones[goal.current - 1].criterion
            lines.append(f"「{goal.title}」权重 {item.weight}/5 · {scope} · 第 {goal.current} 项「{criterion}」")
            if item.cooperate:
                lines.append("  · 自动组队，按需安排一至两人分析、一人独立复核，使用本目标只读材料，全部计入执行请求额度。")
            lines.extend("  · " + line for line in resources.get(goal.id, []))
        if any(item.daily_tasks for item in items):
            lines.extend(
                [
                    f"按北京时间每天合计最多 {policy.daily_tasks} 项，执行模型合计 {policy.daily_requests} 次请求，单项最多 {policy.requests_per_task} 次。",
                    "仅对上述获授权的当前里程碑自动复盘，未开启事件感知时临时跟踪任务变化。过期候选会重新评估。",
                    "自动执行首选离线文字任务和逐项列出的读取，无需逐次确认。复盘和独立核验另计模型调用。",
                    "每次写文件、提交应用都需单独确认。未列出的资源、平台操作和验收均未授权。随时可说“撤销目标自动执行”。",
                ]
            )
        return (
            "\n".join(lines),
            binding,
            partial(portfolio.configure, self.a, policy, expected=binding, bindings=bindings),
        )

    async def _skill(self, change):
        book = self.tasks.agent.goal_skills
        binding, skill = await book.preview(self.a, change.skill_id)
        activate = change.operation == "activate_skill"
        if activate and skill["active"]:
            raise Conflict("already active")
        method = skill["method"]
        label = "启用私有目标技能" if activate else "移除私有目标技能，并取消使用它的在办自主任务"
        team_lines = []
        if plan := skill.get("organization"):
            members = "、".join(plan[k] for k in ("lead", "specialist") if k in plan)
            team_lines.append(f"计划分工（须另行授权组队） {members}，复核方式为{plan['review']}")
            for key, owners in zip(skill["sources"], skill["source_assignments"], strict=True):
                team_lines.append(f"来源 {key} 实际执行人（按工作项） " + "、".join(owners))
        preview = "\n".join(
            [
                f"{label} · {method['goal']}",
                "来源任务 " + "、".join(skill["sources"]),
                *team_lines,
                f"通过 {skill['passed']} 项离线检查 · {skill['approach']}",
                "适用词 " + "、".join(method["triggers"]) + " · 排除词 " + "、".join(method["exclude"]),
                "输入 " + method["inputs"],
                *(f"{i}. {step}" for i, step in enumerate(method["steps"], 1)),
                "工具顺序 " + (" → ".join(skill["tools"]) or "仅离线文字"),
                "停止条件 " + method["stop"],
                "验收 " + method["acceptance"],
                "仅限本人其他匹配目标。不会继承来源数据或权限，写入仍要逐次确认。",
            ]
        )
        return preview, binding, partial(book.decide, self.a, change.skill_id, activate=activate, expected=binding)

    async def _prepare(self, change):
        if isinstance(change, SkillDecision):
            return await self._skill(change)
        if isinstance(change, (Allocate, Revoke)):
            return await self._portfolio(change)
        if isinstance(change, Create):
            due = ""
            if change.target_date is not None:
                if date.fromisoformat(change.target_date).isoformat() != change.target_date:
                    raise ValueError("date")
                due = f" · 目标日期 {change.target_date}"
            preview = f"创建并启用「{change.title}」{due}\n{_criteria(change.plan)}"
            return preview, None, partial(self._create, change)
        goal, tasks = await self._resolve(change.goal_id)
        snapshot = goal.snapshot(tasks)
        preview, apply = await self._operation(goal, tasks, change, snapshot)
        return f"目标「{goal.title}」\n{preview}", (goal.id, snapshot), apply

    async def _operation(self, goal, tasks, change, expected):
        args = self.a, goal.id
        if isinstance(change, (Feedback, Adapt)):
            return self._learning(goal, tasks, change, expected)
        if isinstance(change, Lifecycle):
            return _lifecycle(goal, tasks, change.operation), partial(
                self.manager.manage, *args, change.operation, expected=expected
            )
        if goal.status != "active" or goal.ready:
            raise Conflict("目标没有进行中的里程碑。")
        if isinstance(change, Evidence):
            return await self._evidence(goal, tasks, change, expected)
        if isinstance(change, Schedule):
            label, spec = _schedule(change)
            return label, partial(self.manager.schedule, *args, spec, expected=expected)
        if isinstance(change, Watch):
            label, topics = _watch(change)
            return label, partial(self.manager.watch, *args, topics, expected=expected)
        if isinstance(change, Update):
            if not goal.watch:
                raise Conflict("尚未开启事件感知。")
            return f"记录变化并安排复盘\n{change.text}", partial(
                self.manager.update, *args, self.tasks.id, change.text, expected=expected
            )
        offer = goal.offer
        if (
            not offer
            or offer.id != change.offer_id
            or offer.expires <= self.manager.clock()
            or offer.snapshot != expected
        ):
            raise Stale("offer unavailable")
        return f"授权一次离线后台任务，仅处理以下文字，授权有效期 24 小时\n{offer.objective}", partial(
            self.manager.execute, *args, offer.id
        )

    def _learning(self, goal, tasks, change, expected):
        args = self.a, goal.id
        notice = "变更会更新近期计划，未完成的自主任务可能因依据变化而取消。原有权限和预算上限不变。"
        notice += "更改来源评价或暂停来源学习会移除由此提炼的技能。"
        if isinstance(change, Adapt):
            op = "开启" if change.enabled else "暂停"
            return f"{op}本目标的策略、资源和工具偏好学习，保留已有反馈。\n{notice}", partial(
                self.manager.adapt, *args, change.enabled, expected=expected
            )
        task = tasks[change.task_id]
        if task.status not in {"completed", "failed", "expired"}:
            raise Conflict("任务尚未结束。")
        value = change.value
        label = "清除这项任务的目标反馈"
        if value:
            if not safe_feedback(value.note) or (
                value.source and not any(s.partition(":")[2] == value.source for s in observations(task))
            ):
                raise Denied("unsafe or unknown source")
            label = {"helpful": "有帮助", "unhelpful": "没有帮助", "neutral": "一般"}[value.rating]
            if value.source:
                label += " · 评价来源 " + value.source
            label += "\n" + value.note
        return f"任务 {task.id} · {task.objective[:150]}\n{label}\n{notice}", partial(
            self.manager.feedback, *args, task.id, value, expected=expected
        )

    async def manage_private_goal(self, ctx: RunContext, change: Change) -> str:
        """Propose one goal change as a separate call. Create with verifiable milestones. Accept only completed linked evidence. Execute only an exact preview. The owner approves the displayed action."""
        try:
            with self._access("read"):
                preview, binding, apply = await self._prepare(change)
            if sensitive(preview) or sensitive(canonical(change.model_dump())):
                return "未提交，内容含敏感信息。"
            if any(0x202A <= ord(c) <= 0x202E or 0x2066 <= ord(c) <= 0x2069 for c in preview):
                return "未提交，预览包含不可见的方向控制字符。"
            _approval(ctx, self.turn, change, binding, preview, self.manager.clock())
            return await self._apply(change, apply)
        except Stale:
            return "目标或建议已变化或过期，未执行。请重新核对。"
        except Conflict, Denied, KeyError, ValueError:
            return "未变更，请核对目标、订阅设置、任务状态和验收条件。"

    async def _apply(self, change, apply):
        name, args = "manage_private_goal", change.model_dump()
        await self.turn.reserve_effect(name, args)
        grant = change.offer_id if isinstance(change, Execute) else None
        with self._access("apply", grant):
            if change.operation in {"schedule", "watch", "resume", "execute", "allocate"}:
                await self.tasks.register()
            result = await apply()
        text = self._receipt(change, result)
        await self.turn.confirm_effect(name, args, True, result=text)
        return text

    @staticmethod
    def _receipt(change, result):
        if isinstance(change, Allocate):
            text = f"已应用目标分配方案，有效至北京时间 {local_time(result)}。"
        elif isinstance(change, SkillDecision):
            text = "已启用私有目标技能。" if change.operation == "activate_skill" else "已移除私有目标技能。"
        elif isinstance(change, Feedback):
            text = "已更新本目标的任务反馈。" if change.value else "已清除本目标的这条反馈。"
        elif isinstance(change, Adapt):
            text = "已开启本目标的策略学习。" if change.enabled else "已暂停本目标的策略学习。"
        elif isinstance(change, Revoke):
            text = "已撤销目标自主执行授权，原自动任务已停止。"
        elif isinstance(change, Execute):
            text = f"已安排离线任务 {result.id}。"
        elif isinstance(change, Update):
            text = "变化已记录，将合并复盘。"
        elif isinstance(change, Schedule):
            text = "已设置定期复盘。" + canonical(_schedule_info(result)) if result.schedule else "已关闭定期复盘。"
        elif isinstance(change, Watch):
            text = "已开启事件感知。" + canonical(result.watch.topics) if result.watch else "已关闭事件感知。"
        else:
            text = _summary(result) if result else "已删除目标。"
        return text
