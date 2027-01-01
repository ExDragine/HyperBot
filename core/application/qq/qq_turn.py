"""Bind one authenticated QQ scope, including when a worker inherits another task's context."""

from contextlib import contextmanager

from core.contracts.agent_context import AgentContext
from core.contracts.tools import QQ_SERVICE_TOOLS

from .group_turn import GroupRun, group_run
from .private_turn import SCHEDULED_SCOPES, PrivateChatRun, PrivateRun, private_run


@contextmanager
def bind_turn(scope: PrivateRun | GroupRun | None):
    if scope is not None and not isinstance(scope, (PrivateRun, GroupRun)):
        raise TypeError("invalid QQ scope")
    with (
        private_run.set(scope if isinstance(scope, PrivateRun) else None),
        group_run.set(scope if isinstance(scope, GroupRun) else None),
    ):
        yield


def turn_for_chat(group_id):
    return private_run.get() if group_id is None else group_run.get()


def service_tool_allowed(name: str, context: AgentContext, scope: PrivateRun | GroupRun | None) -> bool:
    """Check both disclosure and invocation of tools that reveal an account or upload a file."""
    if name not in QQ_SERVICE_TOOLS:
        return True
    chat = context.conversation
    if not (
        scope and scope.permits("platform") and chat and context.bot_user_id
        and context.user_id and scope.user_id == context.user_id
        and (context.principal is None or context.principal.id == context.user_id)
    ):
        return False
    if isinstance(scope, GroupRun):
        return (
            name == "deepseek_ocr" and scope.addressed and scope.group_id == context.group_id
            and chat.kind == "group" and chat.conversation_id == str(scope.group_id)
            and chat.account_id == scope.bot_id
        )
    if not (
        isinstance(scope, PrivateChatRun) and context.group_id is None
        and chat.kind == "private" and chat.conversation_id == scope.user_id
    ):
        return False
    if name == "get_deepseek_api_balance":
        from core.application.qq.milky_tools import ToolInputError
        from core.application.qq.platform_authorization import require_bot_owner

        try:
            require_bot_owner(context)
        except (ToolInputError, ValueError):  # No owner authorization without an initialized driver.
            return False
    return True


def current_turn(user_id, group_id):
    scope = turn_for_chat(group_id)
    if scope is not None and (
        scope.user_id != str(user_id) or getattr(scope, "group_id", None) != group_id
    ):
        raise ValueError("group turn identity mismatch" if group_id is not None else "private turn identity mismatch")
    return scope


def scope_for_profile(profile, user_id, group_id):
    if profile not in {"qq", "scheduled-task"}:
        return None
    scope = current_turn(user_id, group_id)
    if profile == "scheduled-task" and (scope is None or scope.scopes != SCHEDULED_SCOPES):
        raise PermissionError("Scheduled task requires a restricted QQ scope")
    return scope
