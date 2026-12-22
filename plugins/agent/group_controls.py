"""Explicit group settings, public memory and topic controls. Never parse model output."""

from hyperbot import GroupProfile

MODES = {"点名": "mention_only", "自动": "auto", "常驻": "always_awake", "每条任务": "every_message_task"}
KINDS = {"知识": "knowledge", "惯例": "convention", "决策": "decision", "成员": "member"}
STATES = {"静音": "muted", "恢复": "open", "结束": "closed"}
HELP = """群助手
/群助手 设置、记忆、话题
/群助手 模式 点名|自动|常驻|每条任务
/群助手 人设 内容、规则 内容、工具 web,skills,workspace,media,team,code,platform,memory、预算 请求数 工具数
/群助手 记住 知识|惯例|决策 键 内容
/群助手 记住 成员 自己的公开信息
/群助手 忘记 类别 键
/群助手 静音|恢复|结束 话题编号
/群助手 执行|规划|后台 目标
/群助手 查看|继续|暂停|取消 任务编号
/群助手 回答 任务编号 答案"""


async def manage(channel, state):
    a, agent = channel.access, channel.agent
    op, _, args = channel.command.partition(" ")
    args = args.strip()
    profile = state.profile
    if op == "设置":
        return f"群设置 · {profile.mode}\n人设 {profile.persona or '默认'}\n规则 {profile.rules or '默认'}\n工具 {', '.join(profile.scopes) or '无'}\n请求 {profile.request_limit} 次，工具 {profile.tool_limit} 次"
    if op in {"模式", "人设", "规则", "工具", "预算"}:
        return await configure(agent, a, op, args, profile)
    if op == "记忆":
        labels = {v: k for k, v in KINDS.items()}
        return (
            "\n".join(f"{labels[m.kind]} · {m.key}  {m.value}（来源 {m.source}）" for m in state.memory)
            or "暂无公开记忆。"
        )
    if op in {"记住", "忘记"}:
        label, _, body = args.partition(" ")
        kind = KINDS[label]
        key, _, value = body.strip().partition(" ")
        if kind == "member":
            key = a.identity.actor_id if op == "记住" or not key else key
            value = body.strip()
        if op == "忘记":
            return "已删除公开记忆。" if await agent.forget(a, kind, key) else "没有这条记忆。"
        await agent.remember(a, kind, key, value, source=channel.seq)
        return "已更新本群公开记忆。"
    if op == "话题":
        rows = sorted(state.topics, key=lambda t: t.updated, reverse=True)
        return (
            "\n".join(
                f"{t.id} · {t.state} · {t.entries[0].text[:42]} "
                + (f"任务 {t.task_id} {t.status}" if t.task_id else "")
                for t in rows[:16]
            )
            or "暂无话题。"
        )
    if op in STATES:
        await agent.control(a, args, STATES[op])
        return f"话题 {args} 已{op}。"
    return HELP


async def configure(agent, a, op, args, profile):
    data = profile.model_dump()
    if op == "模式":
        data["mode"] = MODES.get(args, args)
    elif op == "工具":
        data["scopes"] = [] if args == "无" else list(dict.fromkeys(args.replace("，", ",").split(",")))
    elif op == "预算":
        data["request_limit"], data["tool_limit"] = map(int, args.split())
    else:
        data["persona" if op == "人设" else "rules"] = "" if args == "清空" else args
    await agent.configure(a, GroupProfile.model_validate(data))
    return "群设置已更新。"
