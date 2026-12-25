"""Request-local bridge to an existing QQ Harness. Never expose a second set of tools."""

from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from hyperbot import SessionKey
from hyperbot.atlas.advanced import PLANNING_TOOLS
from hyperbot.atlas.delegation import CONTROL_TOOLS

from .citations import cited_message
from .harness_workspace import normalize_virtual_path
from .tool_errors import WEB_SEARCH_TOOL_NAMES
from .transcript import TurnMessage

# These tools can only look back in the current QQ conversation. Their text is
# context for the next reply, never independent evidence for an external claim.
CHAT_HISTORY_TOOLS = frozenset({"get_recent_conversation", "search_messages", "get_history_messages"})

_INTERNAL = frozenset(
    {
        *CONTROL_TOOLS,
        "ask_parent",
        "load_capability",
        "advisor",
        "run_workflow",
        "list_peers",
        "send_message",
        "read_work_log",
        "search_work_log",
        "exit_plan_mode",
        "plan_snapshot",
        "read_tool_result",
        "grep_tool_result",
        "propose_background",
        "propose_routine",
        "propose_workflow",
        "propose_handoff",
        "project_directory",
        "find_report",
        "read_procedure",
        "private_resources",
        "propose_computer",
        "propose_private_skill",
        "propose_followup",
        "ask_user",
        "ask_user_question",
        "search_tools",
        "read_memory",
        "search_memory",
        *PLANNING_TOOLS,
    }
)


def _is_evidence_file(args) -> bool:
    """Classify the virtual mount without touching the filesystem or changing the receipt."""
    raw = args.get("path") if isinstance(args, dict) else None
    if not isinstance(raw, str) or not raw.strip():
        return False
    try:
        path = normalize_virtual_path(raw)
    except PermissionError:
        return False
    return path not in {"/", "/skills"} and not path.startswith("/skills/")


@dataclass
class HarnessRun:
    user_id: str
    hints: str = ""
    scopes: frozenset[str] | None = None
    managed: frozenset[str] = frozenset()

    def permits(self, scope):
        return self.scopes is None or scope in self.scopes

    def conversational(self, name, reads, domain):
        return True

    def allow_tool(self, name, reads, domain):
        return self.conversational(name, reads, domain) and self.allow_business(name, domain)

    def allow_business(self, name, domain):
        if self.scopes is None:
            return True
        if name in {"deepseek_web_search", "deepseek_read_url", "deepseek_web_fetch", "web_search", "read_url"}:
            return self.permits("web")
        if name in {"get_paint", "get_video", "get_speech", "send_audio", "send_image", "send_video", "send_voice"}:
            return self.permits("media")
        if name in {"webpage_screenshot", "webpage_recording"}:
            return False
        if domain:
            return self.permits("skills")
        return self.permits("platform")

    harness: Any = None
    file_verifier: Any = None
    session_key: SessionKey | None = None
    decision_factory: Any = None
    tools: tuple = ()
    unfinished: bool = False
    mcp_incomplete: set[str] = field(default_factory=set)
    attempted: bool = False
    failed_web_read: bool = False
    tool_names: list[str] = field(default_factory=list)
    observations: list[str] = field(default_factory=list)
    # Receipts paired with successful tool calls, separate from citation labels.
    tool_receipts: list[tuple[str, str]] = field(default_factory=list)

    def _sources(self, message):
        _, sources = cited_message(message)
        self.observations.extend(f"{s.title} {s.url}" for s in sources)
        for block in message.blocks:
            if not isinstance(block, dict) or block.get("type") not in {
                "web_search_call",
                "web_search_tool_result",
                "web_fetch_tool_result",
            }:
                continue
            self.attempted = True
            items = block.get("sources") or block.get("content") or []
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict) and str(item.get("url", "")).startswith(("https://", "http://")):
                        self.observations.append(f"{item.get('title', '')} {item['url']}")

    def observe(self, messages: list[TurnMessage]) -> None:
        """Only match fresh tool returns to actual calls from this run."""
        calls = {}
        for message in messages:
            if message.role == "assistant":
                for call in message.tool_calls:
                    name = call.get("name")
                    if name == "delegate_task" and call.get("args", {}).get("agent_name") in {"analyst", "critic"}:
                        continue
                    if name in _INTERNAL or not call.get("id") or self.context_lookup(name, call.get("args")):
                        continue
                    if name == "read_file" and not _is_evidence_file(call.get("args")):
                        continue
                    self.attempted = True
                    calls[call["id"]] = name
                self._sources(message)
            elif message.role == "tool" and message.tool_call_id:
                name = calls.pop(message.tool_call_id, None)
                if name and name == message.name and message.tool_call_id not in self.mcp_incomplete:
                    self._receipt(name, message)

        # A restored document finishes through answer_task. Only its authenticated
        # result is evidence, never the parent answer or the control receipt.
        if self.harness:
            self._resumed_documents(self.harness.resumed_results)

    def context_lookup(self, name, args):
        return False

    def _resumed_documents(self, completed):
        for member, summary in completed.values():
            if member == "document-agent" and summary.strip():
                self.record_read("delegate_task", True, summary)

    def _receipt(self, name: str, message: TurnMessage) -> None:
        if name == "delegate_task" and self.harness:
            summary = self.harness.delegated_results.get(message.tool_call_id)
            if summary is None:
                return
            message = message.model_copy(update={"content": summary})
        self.record_read(name, message.status != "error", message.text)

    def record_read(self, name: str, success: bool, text: str) -> None:
        self.attempted = True
        if not success:
            if name in WEB_SEARCH_TOOL_NAMES or name == "fetch_page":
                self.failed_web_read = True
        elif text.strip():
            self.tool_names.append(name)
            self.observations.append(f"{name} {text[:360]}")
            self.tool_receipts.append((name, self.observations[-1]))


class PrivateRun(HarnessRun):
    """Private execution scope. Never installed for a group."""


@dataclass
class PrivateChatRun(PrivateRun):
    """Only the live QQ chat treats fetching its own conversation as context assembly."""

    correcting: bool = False
    attempts_left: int | None = None

    def context_lookup(self, name, args):
        if name in CHAT_HISTORY_TOOLS:
            return True
        if not isinstance(args, dict):
            return False
        if name == "get_message":
            return (
                args.get("message_scene") == "friend"
                and (args.get("peer_id") is None or str(args["peer_id"]) == str(self.user_id))
                and not args.get("include_attachments")
                and args.get("attachment_index") is None
            )
        if name == "read_file" and isinstance(path := args.get("path"), str):
            try:
                parts = normalize_virtual_path(path).split("/")
            except PermissionError:
                return False
            return len(parts) == 4 and parts[1] == "memory" and parts[-1] == "SOUL.md"
        return False


private_run: ContextVar[PrivateRun | None] = ContextVar("qq_private_run", default=None)
