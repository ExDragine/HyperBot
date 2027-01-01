"""统一自动任务 Agent 执行 handler。"""


from nonebot import logger
from nonebot.adapters.milky.message import MessageSegment
from nonebot_plugin_alconna import Target, UniMessage

from core.adapters.milky.bindings.qq import qq_artifact_messages
from core.application.qq.milky_tools import resolve_qq_bot
from core.application.qq.scheduled_job import run_scheduled_prompt
from core.bridge.client import AcpRuntime, worker
from core.contracts.tasks import DeliveryLease, ScheduledJob, TaskRunResult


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


async def run_agent_task(
    job_id: str = "", *, claim_token: str | None = None, bot_user_id: str | None = None,
    manager: DeliveryLease | None = None, metadata: ScheduledJob | None = None,
) -> TaskRunResult:
    """执行统一自动任务：跑 Agent，并把最终结果投递到任务目标。"""
    if manager is None:
        from core.bootstrap.services import task_manager

        return await task_manager().run_task_now(job_id)
    if not metadata:
        raise RuntimeError(f"任务 {job_id} 缺少执行快照")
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
        from core.adapters.milky.private_account import allowed

        user = str(metadata.target_id)
        if not claim_token or not allowed(bot, user) or (await worker.operation("qq/credentials", prompt=metadata.prompt))["flagged"]:
            raise PermissionError("私聊定时任务不可用")
    target = _target(metadata)
    result = await run_scheduled_prompt(AcpRuntime(), job_id, bot_user_id, metadata)
    if result.status == "silent":
        return TaskRunResult(output_summary="Agent chose not to reply")

    return await _deliver_result(bot, manager, job_id, claim_token, target, metadata, result)


async def _deliver_result(bot, manager, job_id, claim_token, target, metadata, result):
    group_id = int(metadata.target_id) if metadata.target_type == "group" else None
    output_summary = result.text
    artifacts = result.artifacts if metadata.delivery_mode != "none" else ()
    native_messages = qq_artifact_messages(artifacts) if artifacts else []
    send_text = metadata.delivery_mode == "final" and output_summary
    if not send_text and not native_messages:
        return TaskRunResult(output_summary=output_summary[:1000] or None)

    await manager.begin_agent_delivery(job_id, claim_token, metadata.target_type, metadata.target_id)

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
