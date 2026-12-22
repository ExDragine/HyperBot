"""Request-scoped public QQ capabilities, independent of private resources."""

from contextvars import ContextVar

from hyperbot import GroupContext

from utils.tool_registry import REVIEWED_TOOLS

from .private_turn import HarnessRun

_ACCOUNT_TOOLS = {
    "get_cookies",
    "get_csrf_token",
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
_MEDIA = {"get_paint", "get_video", "get_speech", "webpage_screenshot", "webpage_recording"}


class GroupRun(HarnessRun):
    def __init__(
        self, user_id, group_id, capability: GroupContext, *, memory_store=None, harness=None, decision_factory=None, addressed=True
    ):
        super().__init__(
            user_id, scopes=frozenset(capability.profile.scopes), harness=harness, decision_factory=decision_factory
        )
        self.managed = frozenset({"search_group_memory"})
        self.memory_store = memory_store
        self.group_id = group_id
        self.capability = capability
        self.addressed = addressed

    def allow_business(self, name, domain):
        if name in _ACCOUNT_TOOLS or "private" in name or "friend" in name:
            return False
        if "group_" in name and not self.permits("platform"):
            return False
        if name == "skip_reply":
            return True
        if name in {"webpage_screenshot", "webpage_recording"}:
            return self.addressed and self.permits("web") and self.permits("media")
        if self.harness is None and name in REVIEWED_TOOLS:
            return False
        if self.harness is None and name.startswith(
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
        if self.harness or name in reads or name == "skip_reply":
            return True
        return self.addressed and (domain or name in _MEDIA)


group_run: ContextVar[GroupRun | None] = ContextVar("qq_group_run", default=None)
