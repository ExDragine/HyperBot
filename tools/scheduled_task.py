"""创建和管理统一自动任务工具。"""

import json
import time
import uuid
from typing import Any

from core.application.qq.milky_tools import input_error_text, require_qq_bot
from core.application.qq.qq_services import services_for
from core.capabilities.declarations import ToolFailure, ToolResult, tool
from core.contracts.agent_context import EMPTY_CONTEXT, AgentContext


def _owner_user_id(context: AgentContext) -> str:
    return str(context.user_id or "")


def _default_target(context: AgentContext) -> tuple[str, str] | tuple[None, None]:
    group_id = context.group_id
    if group_id is not None:
        return "group", str(group_id)
    user_id = context.user_id
    if user_id:
        return "user", str(user_id)
    return None, None


async def _validate_target(target_type: str, target_id: str, context: AgentContext) -> str | None:
    bot = require_qq_bot(context)
    if target_type == "group":
        groups = await bot.get_group_list()
        if any(str(getattr(group, "group_id", "")) == str(target_id) for group in groups):
            return None
        return f"Bot 当前不可达群 {target_id}"
    if target_type == "user":
        try:
            await bot.get_friend_info(user_id=int(target_id))
        except Exception:
            return f"Bot 当前不可达用户 {target_id}"
        return None
    return "target_type 只能是 group 或 user"


def _trigger_label(trigger_type: str, trigger_args: dict[str, Any]) -> str:
    if trigger_type == "date":
        return str(trigger_args.get("run_date", "指定时间"))
    if trigger_type == "cron":
        return f"cron {json.dumps(trigger_args, ensure_ascii=False)}"
    if trigger_type == "interval":
        return f"interval {json.dumps(trigger_args, ensure_ascii=False)}"
    return f"{trigger_type} {json.dumps(trigger_args, ensure_ascii=False)}"


@input_error_text
async def create_scheduled_task_record(
    *,
    name: str,
    prompt: str,
    trigger_type: str,
    trigger_args: dict[str, Any],
    target_type: str | None,
    target_id: str | int | None,
    context: AgentContext,
    created_from: str,
    validate_target: bool = True,
) -> str:
    owner_user_id = _owner_user_id(context)
    if not owner_user_id:
        return ToolFailure("缺少用户上下文，无法创建自动任务")

    if (target_type is None) != (target_id is None):
        return ToolFailure("target_type 和 target_id 必须同时传入，或都不传以使用当前会话")

    if target_type is None and target_id is None:
        default_target_type, default_target_id = _default_target(context)
        if default_target_type is None or default_target_id is None:
            return ToolFailure("缺少投递目标：请在群聊/私聊中使用，或显式传入 target_type 和 target_id")
        target_type = default_target_type
        target_id = default_target_id

    target_type = str(target_type)
    target_id = str(target_id)
    bot_user_id = context.bot_user_id
    if not bot_user_id:
        return ToolFailure("当前会话未绑定 QQ 机器人账号。")
    if validate_target:
        error = await _validate_target(target_type, target_id, context)
        if error:
            return ToolFailure(error)

    task_manager = services_for(context).task_manager()
    for _ in range(3):
        job_id = f"scheduled_{owner_user_id}_{uuid.uuid4().hex}_{int(time.time() * 1000)}"
        try:
            await task_manager.register_scheduled_task(
                job_id=job_id,
                name=name[:80] or "自动任务",
                prompt=prompt,
                trigger_type=trigger_type,
                trigger_args=trigger_args,
                owner_user_id=owner_user_id,
                target_type=target_type,
                target_id=target_id,
                description=prompt[:120],
                created_from=created_from,
                bot_user_id=bot_user_id,
            )
        except FileExistsError:
            continue
        break
    else:
        return ToolFailure("自动任务 ID 冲突，创建失败，请稍后重试")
    return f"已创建自动任务 {job_id}，触发时间：{_trigger_label(trigger_type, trigger_args)}，目标：{target_type}:{target_id}"


@tool
async def create_scheduled_task(
    name: str,
    prompt: str,
    trigger_type: str,
    trigger_args: dict,
    target_type: str | None = None,
    target_id: str | int | None = None,
    context: AgentContext = EMPTY_CONTEXT,
) -> str:
    """创建统一自动任务，到点后由 Agent 执行 prompt 并投递最终回复。

    Args:
        name: 任务名称
        prompt: 到点后交给 Agent 执行的任务说明
        trigger_type: APScheduler 触发器类型，支持 date、cron、interval
        trigger_args: APScheduler 触发器参数，例如 {"run_date": "2026-05-16T12:00:00+08:00"}
        target_type: 可选投递目标类型，group 或 user；未传时使用当前会话
        target_id: 可选投递目标 ID；未传时使用当前会话
    """
    return await create_scheduled_task_record(
        name=name,
        prompt=prompt,
        trigger_type=trigger_type,
        trigger_args=trigger_args,
        target_type=target_type,
        target_id=target_id,
        context=context,
        created_from="tool",
        validate_target=True,
    )


@tool
async def list_my_scheduled_tasks(
    include_archived: bool = False, context: AgentContext = EMPTY_CONTEXT
) -> ToolResult:
    """列出当前用户创建的自动任务。QQ 中仅展示列表时，最终回复只写 [[我的自动任务]]，系统会填入本次查询结果。"""
    owner_user_id = _owner_user_id(context)
    if not owner_user_id:
        return ToolResult(ToolFailure("缺少用户上下文，无法查询自动任务"), None)
    task_manager = services_for(context).task_manager()
    tasks = await task_manager.list_tasks(owner_user_id=owner_user_id, include_archived=include_archived)
    if not tasks:
        return ToolResult("你还没有自动任务。", {"tasks": []})
    metadata_map = await task_manager.get_task_metadata_map([task.job_id for task in tasks])
    lines = [f"你的自动任务（{len(tasks)} 个）："]
    rows = []
    for task in tasks:
        metadata = metadata_map.get(task.job_id)
        archived = "已归档" if metadata and metadata.archived else ("启用" if task.enabled else "暂停")
        target = f"{metadata.target_type}:{metadata.target_id}" if metadata else "未知目标"
        lines.append(f"- {task.job_id} [{archived}] {task.name} -> {target}")
        rows.append({"name": task.name, "status": archived, "detail": f"{task.job_id} → {target}"})
    return ToolResult("\n".join(lines), {"tasks": rows})


async def _manage_my_task(job_id: str, context: AgentContext, operation: str) -> str:
    owner_user_id = _owner_user_id(context)
    if not owner_user_id:
        return ToolFailure("缺少用户上下文，无法管理自动任务")
    task_manager = services_for(context).task_manager()
    if not await task_manager.user_can_manage_task(job_id, owner_user_id):
        return ToolFailure(f"没有权限管理任务 {job_id}")
    if operation == "cancel":
        success = await task_manager.archive_task(job_id)
        action = "取消"
    elif operation == "pause":
        success = await task_manager.disable_task(job_id)
        action = "暂停"
    elif operation == "resume":
        success = await task_manager.enable_task(job_id)
        action = "恢复"
    else:
        return ToolFailure(f"未知操作：{operation}")
    return f"任务 {job_id} 已{action}" if success else ToolFailure(f"任务 {job_id} {action}失败")


@tool
async def cancel_my_scheduled_task(job_id: str, context: AgentContext = EMPTY_CONTEXT) -> str:
    """取消当前用户自己的自动任务。"""
    return await _manage_my_task(job_id, context, "cancel")


@tool
async def pause_my_scheduled_task(job_id: str, context: AgentContext = EMPTY_CONTEXT) -> str:
    """暂停当前用户自己的自动任务。"""
    return await _manage_my_task(job_id, context, "pause")


@tool
async def resume_my_scheduled_task(job_id: str, context: AgentContext = EMPTY_CONTEXT) -> str:
    """恢复当前用户自己的自动任务。"""
    return await _manage_my_task(job_id, context, "resume")
