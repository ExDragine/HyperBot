"""Python tool declarations for Pydantic AI, with no model-owned context."""

import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import cached_property
from types import FunctionType
from typing import Any, NamedTuple, Protocol, Self, get_args, get_type_hints

from pydantic_ai import Tool
from pydantic_ai.tools import ToolAnnotations

from utils.agent_context import AgentContext

# Only registered objects from the declared module may receive query privileges.
# Tool names supplied by a provider, skill or MCP server cannot grant themselves access.
PLATFORM_QUERIES = {
    "adapter": frozenset({"get_weekly_quota"}),
    "memory": frozenset({"get_recent_conversation", "search_messages", "get_history_messages"}),
    "milky_file": frozenset({"get_private_file_download_url", "get_group_file_download_url", "get_group_files"}),
    "milky_friend": frozenset({"get_friend_requests"}),
    "milky_group": frozenset({"get_group_announcements", "get_group_essence_messages", "get_group_notifications"}),
    "milky_message": frozenset({"get_message", "get_resource_temp_url", "get_forwarded_messages"}),
    "milky_system": frozenset({
        "get_login_info", "get_impl_info", "get_user_profile", "get_friend_list", "get_friend_info",
        "get_group_list", "get_group_info", "get_group_member_list", "get_group_member_info",
        "get_peer_pins", "get_custom_face_url_list",
    }),
}
# The task snapshot belongs to the requesting user. Its card data must never
# grant group visibility or automatic retries, even if its return type changes.
PLATFORM_ARTIFACT_QUERIES = {"scheduled_task": frozenset({"list_my_scheduled_tasks"})}
SENSITIVE_READS = frozenset({"get_cookies", "get_csrf_token"})
PLATFORM_WRITES = frozenset({
    "send_plain_text", "send_private_message", "send_group_message", "send_image", "send_audio", "send_voice",
    "send_video", "send_emoji", "send_file", "send_at", "send_at_all", "send_text_with_at",
    "recall_private_message", "recall_group_message", "mark_message_as_read",
    "send_friend_nudge", "send_profile_like", "delete_friend", "accept_friend_request", "reject_friend_request",
    "set_peer_pin", "set_avatar", "set_nickname", "set_bio",
    "set_group_name", "set_group_avatar", "set_group_member_card", "set_group_member_special_title",
    "set_group_member_admin", "set_group_member_mute", "set_group_whole_mute", "kick_group_member",
    "send_group_announcement", "delete_group_announcement", "set_group_essence_message", "quit_group",
    "send_group_message_reaction", "send_group_nudge", "accept_group_request", "reject_group_request",
    "accept_group_invitation", "reject_group_invitation",
    "upload_private_file", "upload_group_file", "persist_group_file", "move_group_file", "rename_group_file",
    "delete_group_file", "create_group_folder", "rename_group_folder", "delete_group_folder",
    "create_reminder", "create_scheduled_task", "pause_my_scheduled_task", "resume_my_scheduled_task",
    "cancel_my_scheduled_task",
})
REVIEWED_TOOLS = PLATFORM_WRITES | SENSITIVE_READS
QQ_SERVICE_TOOLS = frozenset({"get_deepseek_api_balance", "deepseek_ocr"})
# Keep the names reserved even when a host never imports the corresponding
# modules. A tool override or MCP server cannot reintroduce an absent QQ tool.
QQ_TOOL_NAMES = REVIEWED_TOOLS.union(
    QQ_SERVICE_TOOLS, *PLATFORM_QUERIES.values(), *PLATFORM_ARTIFACT_QUERIES.values(),
)


class ToolHTTPError(Exception):
    """Keep the response for status and Retry-After, without copying its body into the error."""

    def __init__(self, response):
        self.response = response
        super().__init__(f"HTTP {response.status_code}")


class ToolFailure(str):
    """A declared failure, still text for callers outside the agent.

    Only use plain text for safe, definitive refusals. A captured exception is
    classified by the runner and its raw text never goes to the model.
    """

    cause: Exception | None

    def __new__(cls, message: str, *, cause: Exception | None = None):
        value = super().__new__(cls, message)
        value.cause = cause
        return value


class NamedTool(Protocol):
    @property
    def name(self) -> str: ...


class ToolResult(NamedTuple):
    """Model-visible content paired with a local artifact for delivery."""

    content: str | list[dict]
    artifact: Any = None


class LocalQuery(Tool[AgentContext]):
    """Native text query. Only the host registry can grant read-only access."""

    def __init__(
        self, function: Callable[..., str | Awaitable[str]], *, name: str | None = None,
        description: str | None = None,
    ):
        super().__init__(
            function, name=name, description=description, sequential=True, max_retries=2,
            annotations=ToolAnnotations(read_only=True), metadata={"hyperbot_local": True},
        )
        if self.function_schema.return_schema.get("type") != "string":
            raise TypeError(f"LocalQuery {self.name} must declare a text return type")

    @classmethod
    def with_context(
        cls, handler: FunctionType,
    ) -> Callable[[Callable[..., Awaitable[str]]], Self]:
        """Reuse the public handler's name and docs, keeping the SDK entry's typed signature."""
        def register(entry: Callable[..., Awaitable[str]]) -> Self:
            # functools.wraps would make the SDK inspect the handler's private context parameter.
            entry.__doc__ = handler.__doc__
            return cls(entry, name=handler.__name__)

        return register


@dataclass(frozen=True)
class ToolSpec:
    function: FunctionType

    @property
    def name(self) -> str:
        return self.function.__name__

    @property
    def description(self) -> str:
        return inspect.getdoc(self.function) or self.name

    @cached_property
    def returns_artifact(self) -> bool:
        result = get_type_hints(self.function).get("return")
        return result is ToolResult or ToolResult in get_args(result)

    def __call__(self, *args, **kwargs):
        return self.function(*args, **kwargs)


def tool(function: FunctionType) -> ToolSpec:
    return ToolSpec(function)
