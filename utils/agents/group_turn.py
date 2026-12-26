"""Request-scoped public QQ capabilities, independent of private resources."""

import hashlib
import json
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING

from utils.tool_registry import REVIEWED_TOOLS

from .harness_workspace import HarnessWorkspace
from .private_turn import SCHEDULED_SCOPES, HarnessRun

if TYPE_CHECKING:
    from .qq_tasks import GroupCheckpoint

_ACCOUNT_TOOLS = {
    "get_cookies",
    "get_csrf_token",
    "get_deepseek_api_balance",
    "get_custom_face_url_list",
    "get_login_info",
    "get_impl_info",
    "get_group_list",
    "get_group_notifications",
    "get_user_profile",
    "get_peer_pins",
    "set_peer_pin",
    "set_avatar",
    "set_bio",
    "set_nickname",
    "send_profile_like",
    "quit_group",
    "mark_message_as_read",
    "accept_group_request",
    "accept_group_invitation",
    "reject_group_request",
    "reject_group_invitation",
    "send_plain_text",
    "send_group_message",
}
_MEDIA = {"get_paint", "get_video", "get_speech", "deepseek_ocr", "webpage_screenshot", "webpage_recording"}


_NOTES = Path("cache/hyperbot/groups")


def _room_key(bot, group):
    # Keep the existing native Harness notebooks separated by QQ account and group.
    data = json.dumps([f"qq:{bot}", f"group:{group}"], separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


async def clear_group_memory(bot, group):
    await HarnessWorkspace.clear_group_memory(_NOTES, _room_key(bot, group))


class GroupRun(HarnessRun):
    def __init__(
        self, user_id, group_id, *, bot_id, addressed=True, scheduled=False,
        input_text=None, checkpoint: GroupCheckpoint | None = None, on_recovery=None,
    ):
        scopes = SCHEDULED_SCOPES if scheduled else frozenset({
            "web", "skills", "workspace", "media", "platform", "memory", "planning", "team",
        })
        super().__init__(user_id, scopes=scopes)
        self.group_id = group_id
        self.bot_id = str(bot_id)
        self.addressed = addressed
        self.input_text = input_text
        self.checkpoint = checkpoint if addressed and not scheduled else None
        self.on_recovery = on_recovery
        self.room = _room_key(bot_id, group_id)

    def memory_store(self):
        return HarnessWorkspace.group_memory_store(_NOTES, self.room)

    def allow_business(self, name, domain):
        if name in {"get_weekly_quota", "deepseek_ocr"}:
            return self.addressed and self.permits("platform")
        if name in _ACCOUNT_TOOLS or "private" in name or "friend" in name:
            return False
        if "group_" in name and not self.permits("platform"):
            return False
        if name == "skip_reply":
            return True
        if name in {"webpage_screenshot", "webpage_recording"}:
            return self.addressed and self.permits("platform") and self.permits("web") and self.permits("media")
        if name in REVIEWED_TOOLS:
            return False
        if name.startswith(
            (
                "send_",
                "create_",
                "delete_",
                "set_",
                "kick_",
                "recall_",
                "pause_",
                "resume_",
                "cancel_",
                "upload_",
                "rename_",
                "move_",
                "persist_",
            )
        ):
            return False
        return super().allow_business(name, domain)

    def permits_call(self, args):
        return (
            all(
                str(args[k]) == str(self.group_id)
                for k in ("group_id", "peer_id", "target_group_id")
                if args.get(k) is not None
            )
            and args.get("message_scene", "group") == "group"
        )

    def conversational(self, name, reads, domain):
        if name in reads or name == "skip_reply":
            return True
        return self.addressed and (domain or name in _MEDIA)


group_run: ContextVar[GroupRun | None] = ContextVar("qq_group_run", default=None)
