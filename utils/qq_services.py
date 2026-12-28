"""Trusted QQ services supplied by the host, outside model-visible tool arguments."""

from __future__ import annotations

from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from utils.agent_context import AgentContext
    from utils.database import Message


# Discovery and adapter overrides must select the same QQ tool families.
QQ_MODULE_CAPABILITIES = MappingProxyType({
    "adapter": frozenset({"qq:message"}),
    "milky_file": frozenset({"qq:file"}),
    "milky_friend": frozenset({"qq:friend"}),
    "milky_group": frozenset({"qq:group"}),
    "milky_message": frozenset({"qq:message"}),
    "milky_system": frozenset({"qq:system"}),
})
QQ_TOOL_MODULES = frozenset(QQ_MODULE_CAPABILITIES)
BROAD_QQ_CAPABILITIES = frozenset({"qq", "platform:qq", "qq:tools"})


class ScheduledTasks(Protocol):
    """Clockwork operations used by the QQ task tools."""

    async def register_scheduled_task(
        self, *, job_id: str, name: str, prompt: str, trigger_type: str, trigger_args: dict,
        owner_user_id: str, target_type: str, target_id: str, bot_user_id: str,
        description: str, created_from: str,
    ) -> object: ...
    async def list_tasks(self, *, owner_user_id: str, include_archived: bool) -> list[Any]: ...
    async def get_task_metadata_map(self, job_ids: list[str]) -> dict[str, Any]: ...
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

    async def search_messages(
        self, *, bot_user_id: int, group_id: int | None, user_id: int | None, **filters: Any,
    ) -> list[Message]: ...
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


def default_qq_services() -> QqServices:
    """Resolve the local QQ host only on demand, never during tool discovery."""
    from plugins.agent.adapters.milky_services import milky_services

    return milky_services


def services_for(context: AgentContext) -> QqServices:
    if context.qq_services is not None:
        return context.qq_services
    return default_qq_services()
