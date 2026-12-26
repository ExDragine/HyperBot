"""统一自动任务 Agent 执行 handler。"""

import time

from nonebot import logger
from nonebot.adapters.milky.message import MessageSegment
from nonebot_plugin_alconna import Target, UniMessage

from plugins.agent.adapters.qq import QqMessageAdapter, qq_artifact_messages
from utils.agents import ChatEngine
from utils.agents.artifacts import result_artifacts
from utils.agents.group_turn import GroupRun
from utils.agents.message_envelope import build_agent_message_payload, serialize_agent_payload
from utils.agents.private_turn import SCHEDULED_SCOPES, PrivateRun
from utils.agents.qq_turn import bind_turn
from utils.agents.runtime import conversation_workspace_key
from utils.agents.runtime_gateway import AgentRuntimeRequest, HyperBotRuntime
from utils.message import outgoing_message_content
from utils.milky_tools import resolve_qq_bot

from .task_models import ScheduledTaskMetadata, TaskRunResult


def _target(metadata):
    if metadata.target_type == "group":
        return Target.group(str(metadata.target_id))
    if metadata.target_type == "user":
        return Target.user(str(metadata.target_id))
    raise ValueError(f"不支持的任务目标类型: {metadata.target_type}")


async def _send_final_text(bot, metadata, target: Target, final_text: str, mention_user_id: str | None) -> None:
    if metadata.target_type == "group" and mention_user_id:
        await bot.send_group_message(
            group_id=int(metadata.target_id),
            message=[
                MessageSegment.mention(int(mention_user_id)),
                MessageSegment.text(f" {final_text}"),
            ],
        )
        return
    await UniMessage.text(final_text).send(target=target, bot=bot)


def _require_agent_success(result) -> None:
    if not isinstance(result, dict) or "response" not in result:
        raise RuntimeError("Agent 自动任务没有返回有效响应")
    if result.get("error") or result.get("status") in {"failed", "timeout", "cancelled"}:
        message = (
            f"Agent 自动任务执行失败: {result.get('error_code') or result.get('error') or result['status']}"
            f" (run_id={result.get('run_id', 'unknown')})"
        )
        if result.get("status") == "timeout":
            raise TimeoutError(message)
        raise RuntimeError(message)


async def run_agent_task(
    job_id: str = "", *, claim_token: str | None = None, bot_user_id: str | None = None,
    manager=None, metadata: ScheduledTaskMetadata | None = None,
) -> TaskRunResult:
    """执行统一自动任务：跑 Agent，并把最终结果投递到任务目标。"""
    if manager is None:
        from plugins.clockwork import task_manager

        return await task_manager.run_task_now(job_id)
    if not metadata:
        raise RuntimeError(f"任务 {job_id} 缺少 ScheduledTaskMetadata")
    if metadata.archived:
        raise RuntimeError(f"任务 {job_id} 已归档")

    if not bot_user_id:
        raise RuntimeError("自动任务未绑定机器人账号，请使用目标账号重新创建")
    bot = resolve_qq_bot(bot_user_id)
    if (
        metadata.target_type == "user"
        and metadata.delivery_mode == "final"
        and str(metadata.target_id) == str(metadata.owner_user_id)
    ):
        from plugins.agent.private_account import allowed

        user = str(metadata.target_id)
        if not claim_token or not allowed(bot, user, metadata.prompt):
            raise PermissionError("私聊定时任务不可用")
    # A scheduler firing never inherits a foreground turn or its platform permissions.
    owner = str(metadata.owner_user_id or metadata.target_id)
    scope = (
        GroupRun(owner, int(metadata.target_id), bot_id=bot_user_id, scheduled=True)
        if metadata.target_type == "group" else PrivateRun(owner, scopes=SCHEDULED_SCOPES)
    )
    with bind_turn(scope):
        return await _run_direct_task(bot, job_id, bot_user_id, metadata, manager, claim_token)


async def _run_direct_task(
    bot,
    job_id: str,
    bot_user_id: str,
    metadata: ScheduledTaskMetadata,
    manager,
    claim_token: str | None,
) -> TaskRunResult:
    target = _target(metadata)
    group_id = int(metadata.target_id) if metadata.target_type == "group" else None
    owner_user_id = str(metadata.owner_user_id or metadata.target_id)
    now_ms = int(time.time() * 1000)
    messages = [
        {
            "role": "user",
            "content": serialize_agent_payload(
                build_agent_message_payload(
                    timestamp_ms=now_ms,
                    user_id=owner_user_id,
                    group_id=group_id,
                    user_name=f"ScheduledTask:{job_id}",
                    role="user",
                    content=metadata.prompt,
                )
            ),
        }
    ]

    cognitive = ChatEngine()
    result = await HyperBotRuntime(cognitive).run(AgentRuntimeRequest(
        session_id=f"scheduled-task:{job_id}",
        prompt=metadata.prompt,
        messages=tuple(messages),
        user_id=owner_user_id,
        user_name=f"ScheduledTask:{job_id}",
        group_id=group_id,
        conversation=QqMessageAdapter(bot_user_id).conversation(
            group_id=group_id, user_id=metadata.target_id,
        ),
        workspace_key=conversation_workspace_key(owner_user_id, group_id),
        job_prompt="scheduled-task",
    ))
    _require_agent_success(result)
    if result.get("should_reply") is False:
        return TaskRunResult(output_summary="Agent chose not to reply")

    response = result.get("response") or {}
    response_messages = response.get("messages") or []
    output_summary = outgoing_message_content(response_messages[-1]).strip() if response_messages else ""
    artifacts = result_artifacts(result) if metadata.delivery_mode != "none" else ()
    native_messages = qq_artifact_messages(artifacts) if artifacts else []
    send_text = metadata.delivery_mode == "final" and output_summary
    if not send_text and not native_messages:
        return TaskRunResult(output_summary=output_summary[:1000] or None)

    manager.begin_agent_delivery(job_id, claim_token, metadata.target_type, metadata.target_id)

    messages_sent = 0
    try:
        for artifact in native_messages:
            await artifact.send(target=target, bot=bot)
            messages_sent += 1
        if send_text:
            await _send_final_text(bot, metadata, target, output_summary, metadata.owner_user_id)
            messages_sent += 1
    except Exception as exc:
        logger.warning("任务 {} 投递中断: {}", job_id, type(exc).__name__)
        return TaskRunResult(
            status="partial" if messages_sent else "unknown",
            messages_sent=messages_sent,
            groups_sent=[group_id] if group_id is not None and messages_sent else [],
            output_summary=type(exc).__name__,
        )
    return TaskRunResult(
        groups_sent=[group_id] if group_id is not None and messages_sent else [],
        messages_sent=messages_sent,
        output_summary=output_summary[:1000] or None,
    )
