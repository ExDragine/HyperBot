"""Run a scheduled prompt in an isolated scope without a platform client."""

import time

from core.application.qq.group_turn import GroupRun
from core.application.qq.messages import QqMessageAdapter
from core.application.qq.private_turn import SCHEDULED_SCOPES, PrivateRun
from core.application.qq.qq_turn import bind_turn
from core.concurrency import conversation_workspace_key
from core.contracts.message_envelope import build_agent_message_payload, serialize_agent_payload
from core.contracts.runtime import AgentRuntimeRequest, AgentRuntimeResult, PromptRuntime
from core.contracts.tasks import ScheduledJob


def _require_agent_success(result: AgentRuntimeResult) -> None:
    if result.error or result.status not in {"success", "silent"}:
        message = (
            f"Agent 自动任务执行失败: {result.error_code or result.error or result.status}"
            f" (run_id={result.run_id or 'unknown'})"
        )
        if result.status == "timeout":
            raise TimeoutError(message)
        raise RuntimeError(message)


async def run_scheduled_prompt(
    runtime: PromptRuntime, job_id: str, bot_user_id: str, metadata: ScheduledJob,
) -> AgentRuntimeResult:
    if metadata.target_type not in {"user", "group"} or not bot_user_id or metadata.archived:
        raise ValueError("Invalid scheduled task binding")
    group_id = int(metadata.target_id) if metadata.target_type == "group" else None
    owner = str(metadata.owner_user_id or metadata.target_id)
    scope = (
        GroupRun(owner, group_id, bot_id=bot_user_id, scheduled=True)
        if group_id is not None else PrivateRun(owner, scopes=SCHEDULED_SCOPES)
    )
    now_ms = int(time.time() * 1000)
    messages = [
        {
            "role": "user",
            "content": serialize_agent_payload(
                build_agent_message_payload(
                    timestamp_ms=now_ms,
                    user_id=owner,
                    group_id=group_id,
                    user_name=f"ScheduledTask:{job_id}",
                    role="user",
                    content=metadata.prompt,
                )
            ),
        }
    ]

    request = AgentRuntimeRequest(
        session_id=f"scheduled-task:{job_id}",
        prompt=metadata.prompt,
        messages=tuple(messages),
        user_id=owner,
        user_name=f"ScheduledTask:{job_id}",
        group_id=group_id,
        conversation=QqMessageAdapter(bot_user_id).conversation(
            group_id=group_id, user_id=metadata.target_id,
        ),
        workspace_key=conversation_workspace_key(owner, group_id),
        job_prompt="scheduled-task",
    )
    # A worker must never inherit the privileges of the requesting live turn.
    with bind_turn(scope):
        result = await runtime.prompt(request)
    _require_agent_success(result)
    return result
