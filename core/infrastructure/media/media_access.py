"""Shared access checks for media commands and agent tools."""

from collections.abc import Sequence

from core.contracts.agent_context import AgentContext
from core.infrastructure.configs import RuntimeConfig

MEDIA_ACCESS_DENIED = "没有权限使用媒体生成功能"


def _contains_id(values: Sequence[int | str], target: int | str | None) -> bool:
    if target in (None, "", 0, "0"):
        return False
    return any(str(value) == str(target) for value in values)


def has_media_permission(
    user_id: int | str | None,
    group_id: int | str | None,
    *,
    policy: RuntimeConfig,
) -> bool:
    """Apply the shared media-generation policy, with blacklists taking priority."""
    if _contains_id(policy.PAINT_BLACKLIST_PERSON_LIST, user_id):
        return False
    if _contains_id(policy.PAINT_BLACKLIST_GROUP_LIST, group_id):
        return False
    if not policy.PAINT_WHITELIST_MODE:
        return True
    return _contains_id(policy.PAINT_WHITELIST_PERSON_LIST, user_id) or _contains_id(
        policy.PAINT_WHITELIST_GROUP_LIST, group_id
    )


def has_media_tool_permission(context: AgentContext, *, policy: RuntimeConfig) -> bool:
    return has_media_permission(context.user_id, context.group_id, policy=policy)
