"""Pure local and virtual mount resolution shared by QQ and workspace tools."""

from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.contracts.agent_context import AgentContext


def resolve_local_path(source: str, root_dir: str | None = None) -> Path | None:
    """Resolve *source* to an existing :class:`Path`.

    When *root_dir* is given, *source* MUST stay inside that sandbox —
    otherwise ``None`` is returned.  Absolute paths without *root_dir* are
    rejected for the same reason.
    """
    if root_dir:
        root = Path(root_dir).resolve()
        normalized = source.lstrip("/")
        candidate = (root / normalized).resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            return None
        if candidate.is_file():
            return candidate
        return None

    path = Path(source)
    if path.is_absolute():
        return None
    resolved = path.resolve()
    if resolved.is_file():
        return resolved
    return None


def resolve_virtual_path(source: str, virtual_roots: Mapping[str, str], *, blocked_paths=()) -> Path | None:
    """Resolve an agent virtual path against its explicitly mounted roots.

    Routes use the same virtual prefixes as the Harness workspace. The longest
    matching route wins, and reserved mounts cannot fall through to the default
    workspace route.
    """
    raw = source.strip()
    if not raw:
        return None
    virtual_path = raw if raw.startswith("/") else f"/{raw}"

    normalized_routes: list[tuple[str, Path]] = []
    for prefix, root_dir in virtual_roots.items():
        normalized_prefix = f"/{prefix.strip('/')}" if prefix != "/" else "/"
        if normalized_prefix != "/":
            normalized_prefix += "/"
        normalized_routes.append((normalized_prefix, Path(root_dir).resolve()))

    for prefix, root in sorted(normalized_routes, key=lambda item: len(item[0]), reverse=True):
        if prefix == "/":
            if virtual_path.startswith(("/memory/", "/skills/")):
                continue
            relative = virtual_path.lstrip("/")
        elif virtual_path.startswith(prefix):
            relative = virtual_path[len(prefix) :]
        else:
            continue

        candidate = (root / relative).resolve()
        try:
            canonical = prefix + candidate.relative_to(root).as_posix()
        except ValueError:
            return None
        if any(canonical == blocked or (blocked.endswith("/") and canonical.startswith(blocked)) for blocked in blocked_paths):
            return None
        return candidate if candidate.is_file() else None
    return None


def resolve_context_file(source: str, context: AgentContext) -> Path | None:
    """Use the mounts and withdrawal restrictions of the same authenticated turn."""
    return resolve_virtual_path(source, context.virtual_roots, blocked_paths=context.blocked_virtual_paths)
