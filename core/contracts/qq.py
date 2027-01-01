"""Trusted QQ platform ports. No credentials or live clients in model inputs."""

from collections.abc import Mapping, Sequence
from typing import Any, Protocol


class HistoryMessage(Protocol):
    """Read model consumed by the history tools, independent of the persistence layer."""

    time: int
    group_id: int | None
    msg_id: int | None
    user_id: int
    user_name: str | None
    role: str
    content: str
    raw_segments_json: str | None


def resolve_message_sender_user_id(message: HistoryMessage) -> int | None:
    """Return the real author while safely handling legacy private assistants."""
    sender_user_id = getattr(message, "sender_user_id", None)
    if sender_user_id is not None:
        return int(sender_user_id)
    if getattr(message, "group_id", None) is None and getattr(message, "role", "user") == "assistant":
        return None
    return int(message.user_id)


class TaskSummary(Protocol):
    job_id: str
    name: str
    enabled: bool


class TaskTarget(Protocol):
    target_type: str
    target_id: str
    archived: bool


class ScheduledTasks(Protocol):
    """Clockwork operations used by the QQ task tools."""

    async def register_scheduled_task(
        self, *, job_id: str, name: str, prompt: str, trigger_type: str, trigger_args: dict,
        owner_user_id: str, target_type: str, target_id: str, bot_user_id: str,
        description: str, created_from: str,
    ) -> object: ...
    async def list_tasks(self, *, owner_user_id: str, include_archived: bool) -> Sequence[TaskSummary]: ...
    async def get_task_metadata_map(self, job_ids: list[str]) -> Mapping[str, TaskTarget]: ...
    async def user_can_manage_task(self, job_id: str, user_id: str) -> bool: ...
    async def archive_task(self, job_id: str) -> bool: ...
    async def disable_task(self, job_id: str) -> bool: ...
    async def enable_task(self, job_id: str) -> bool: ...


class QqServices(Protocol):
    """A host resolves a live account and shared stores afresh for each operation.

    The account exposes the QQ API methods used by the individual platform tools.
    Neither native clients nor an authorization decision are cached on the turn.
    """

    def get_bot(self, account: str) -> Any: ...
    def is_bot_owner(self, user_id: str) -> bool: ...
    def group_wake_word(self, group_id: int) -> str | None: ...
    def task_manager(self) -> ScheduledTasks: ...
    async def weekly_quota_text(self, user_id: str) -> str: ...

    async def search_messages(
        self, *, bot_user_id: int, group_id: int | None, user_id: int | None, **filters: Any,
    ) -> Sequence[HistoryMessage]: ...
    async def recalled_history(self, bot_id: int, group_id: int, sequences: list[int | None]) -> set[str]: ...
    async def recalled_attachment_paths(self, bot_id: int, group_id: int) -> list[str]: ...
    async def message_recalled(self, bot_id: int, group_id: int, message_seq: int) -> bool: ...

    async def load_attachments(
        self, bot: Any, scene: str, peer_id: int, message_seq: int, *,
        workspace_key: str, memory_dir: str, attachment_index: int | None,
    ) -> dict: ...

    async def send_mention(
        self, bot: Any, group_id: int, *, user_id: int | None, text: str | None = None,
    ) -> object: ...
