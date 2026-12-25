"""Bind one authenticated QQ scope, including when a worker inherits another task's context."""

from contextlib import contextmanager

from .group_turn import GroupRun, group_run
from .private_turn import SCHEDULED_SCOPES, PrivateRun, private_run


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
