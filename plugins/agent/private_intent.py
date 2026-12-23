"""High-confidence shortcuts for authenticated QQ private text only."""

import re
import time
from collections import OrderedDict

from hyperbot.atlas.advanced import PLAN_APPROVAL

from utils.ens_common import CITY_COORDS

from .private_tasks import TASK_STATES, goal_effect, questions

# A restart or an intervening message loses the shortcut, never the durable /回答 route.
_prompts: OrderedDict[str, tuple[str, int, float]] = OrderedDict()
_LISTS = {
    "/atlas 列表": r"(?:(?:我?(?:现在|目前)?还?有(?:什么|哪些|多少)|(?:看看|列出|查看|查)(?:一下)?(?:我的?)?)(?:待办)?任务|我的任务(?:列表|怎么样了)?|任务进度怎么样)",
    "/通知": r"我?(?:最近|今天)?有(?:没有|什么|哪些)(?:新的?|未读的?)?通知|(?:看看|查看|列出)(?:我的?|最近的?)?(?:未读)?通知",
    "/私有技能": r"你(?:现在|都)?(?:学会了?|会|有)(?:什么|哪些)(?:新|私有)?技能|(?:看看|查看|列出)(?:我的?|你的?)?私有技能",
    "/跟进": r"(?:我还?有(?:什么|哪些)|(?:查看|看看|列出)我的?)(?:提醒|跟进)",
    "/例行": r"(?:我还?有(?:什么|哪些)|(?:查看|看看|列出)我的?)例行任务",
}
_TARGET = re.compile(
    r"(继续|恢复|暂停|取消|删除|查看)(?:(?:刚才|上一个|刚刚|之前|上次)(?:的)?(?:那个)?任务|任务\s*([a-f0-9]{16}))"
)
_NUMBER = r"(?:\d{1,2}|[零一二两三四五六七八九十]{1,3})"
_CLOCK = rf"(今天|明天|后天|\d{{4}}-\d{{2}}-\d{{2}})?\s*(上午|下午|晚上|早上)?\s*({_NUMBER})(?:点(半|一刻|三刻|{_NUMBER}分|\d{{1,2}})?|[:：](\d{{2}}))"
_WHEN = re.compile(_CLOCK + r"\s*[，,]?\s*提醒我\s*(.+)")
_REMIND = re.compile(r"提醒我\s*" + _CLOCK + r"\s*[，,]?\s*(.+)")


def _number(text):
    if text.isdecimal():
        return int(text)
    digits = "零一二三四五六七八九"
    text = text.replace("两", "二")
    if len(text) == 1 and text in digits:
        return digits.index(text)
    if re.fullmatch(r"[一二三四五]?十[一二三四五六七八九]?", text):
        tens, _, units = text.partition("十")
        return 10 * digits.index(tens or "一") + digits.index(units or "零")
    raise ValueError("ambiguous time")


def _reminder(match):
    day, period, hour, minute, clock_minute, body = match.groups()
    try:
        h = _number(hour)
        m = _number(
            {"一刻": "15", "半": "30", "三刻": "45"}.get(minute, minute or clock_minute or "0").removesuffix("分")
        )
    except ValueError:
        return ""
    if h > 23 or m > 59 or (period and not 1 <= h <= 12) or not body.strip():
        return ""
    return f"{day or ''}{'上午' if period == '早上' else period or ''}{h}:{m:02d} 提醒我{body.strip()}"


def shortcut(text):
    for command, pattern in _LISTS.items():
        if re.fullmatch(pattern, text):
            return command
    if match := re.fullmatch(
        r"(?:找(?:一下|找)?|查看|搜索|看看)(?:之前|上次|以前|最近)的?(.{0,48}?)(?:报告|成果)", text
    ):
        keyword = match[1].strip()
        return f"/成果 搜索 {keyword}" if keyword else "/成果"
    return ""


def remember_question(owner, task):
    if (task.delegated and not goal_effect(task)) or len(task.questions) != 1:
        return
    q = task.questions[0]
    if not q.id.startswith("action_goal_") and (
        q.id == PLAN_APPROVAL or q.id.startswith(("action_", "step_", "mcp_", "login_"))
    ):
        return
    _prompts[owner] = (task.id, task.revision, time.monotonic() + 300)
    if len(_prompts) > 1024:
        _prompts.popitem(last=False)


def _answer(task, text):
    if task.status != "waiting" or len(task.questions) != 1:
        return ""
    q = task.questions[0]
    if goal_effect(task):
        return {"确认执行": "批准", "拒绝": "拒绝", "取消": "拒绝"}.get(text, "")
    if q.id.startswith("action_goal_"):
        if text in {"确认", "批准", "同意", "确认执行", "就这么办"}:
            return "批准"
        return "拒绝" if text in {"拒绝", "取消", "算了", "不确认"} else ""
    if text in {"批准", "拒绝", "同意", "确认", "取消"}:
        return ""
    if q.options:
        return text if text in q.options else ""
    if match := re.fullmatch(r"(?:我的)?回答是[：:]?\s*(.{1,128})", text):
        return match[1]
    if re.search("城市|哪个市", q.question) and (text in CITY_COORDS or text.removesuffix("市") in CITY_COORDS):
        return text
    return ""


async def _target(tasks, match):
    op, key = match.groups()
    if op == "恢复":
        op = "继续"
    rows = await tasks.agent.list(tasks.a)
    if key:
        rows = [t for t in rows if t.id == key]
    elif op in {"取消", "暂停", "继续"}:
        rows = [t for t in rows if t.status in {"queued", "running", "waiting", "paused", "blocked"}]
    if len(rows) != 1:
        return (
            "",
            "请先发送 /atlas 查看任务，再指定任务编号。"
            if not rows
            else "有多个匹配任务，请指定编号。\n"
            + "\n".join(f"/atlas {op} {t.id} · {TASK_STATES[t.status]} {t.objective[:40]}" for t in rows[-8:]),
        )
    task = rows[0]
    command = f"/atlas {op} {task.id}"
    if op in {"取消", "暂停", "删除"}:
        return "", f"目标任务 {task.id} · {task.objective[:55]}\n确认{op}请发送 {command}"
    if op == "继续" and task.status == "waiting":
        if goal_effect(task):
            tasks.reply_to = task
        return "", questions(task)
    return command, ""


async def _preview_goal_effect(tasks):
    pending = [t for t in await tasks.agent.list(tasks.a) if goal_effect(t)]
    if not pending:
        return "当前没有待确认的目标操作。"
    tasks.reply_to = pending[0]
    return questions(pending[0])


async def resolve_intent(tasks, text):
    """Resolve direct replies to the exact prompt delivered in the preceding turn."""
    prompt = _prompts.pop(tasks.a.owner, None)
    if not text or text.startswith("/") or "\n" in text or len(text) > 512:
        return "", ""
    plain = re.sub(r"^(?:请|麻烦)?(?:帮我|给我)?\s*", "", text).rstrip("。？！!? ")
    if plain in {"查看待确认的目标操作", "查看待审批的目标操作"}:
        return "", await _preview_goal_effect(tasks)
    match = _WHEN.fullmatch(plain) or _REMIND.fullmatch(plain)
    if match and (reminder := _reminder(match)):
        try:
            return "", await tasks.propose_followup(reminder)
        except ValueError:
            return "", "请提供有效的未来提醒时间（北京时间）和提醒内容。"
    if command := shortcut(plain):
        return command, ""
    if match := _TARGET.fullmatch(plain):
        return await _target(tasks, match)
    if prompt and time.monotonic() < prompt[2]:
        waiting = [
            t for t in await tasks.agent.list(tasks.a)
            if t.status == "waiting" and (
                t.id == prompt[0] or not t.questions or not t.questions[0].id.startswith("action_goal_")
            )
        ]
        task = next((t for t in waiting if (t.id, t.revision) == prompt[:2]), None)
        if not task or len(task.questions) != 1:
            return "", ""
        goal = task.questions[0].id.startswith("action_goal_")
        if (goal or len(waiting) == 1) and (answer := _answer(task, text.rstrip("。！!") if goal else text)):
            tasks.reply_to = task
            return f"/回答 {prompt[0]} {answer}", ""
    return "", ""
