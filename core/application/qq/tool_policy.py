"""QQ tool families, required grants and deferred skill exposure."""

from types import MappingProxyType

from core.contracts.tools import PLATFORM_ARTIFACT_QUERIES, PLATFORM_QUERIES, REVIEWED_TOOLS
from core.tool_selection import _merge_named_items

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


QQ_POLICY_MODULES = (
    QQ_TOOL_MODULES | frozenset(PLATFORM_QUERIES)
    | frozenset(PLATFORM_ARTIFACT_QUERIES) | {"reminder"}
)
QQ_SKILLS = {
    "milky_group": "qq-group",
    "milky_file": "qq-files",
    "milky_friend": "qq-account",
    "milky_system": "qq-account",
    "paint": "qq-media",
    "video": "qq-media",
    "speech": "qq-media",
    "scheduled_task": "qq-tasks",
    "reminder": "qq-tasks",
}


_QQ_COMMON_DEFAULT_MODULES = frozenset(
    {"milky_file", "milky_friend", "milky_system", "paint", "video", "speech", "reminder", "scheduled_task"}
)
_QQ_COMMON_DEFAULT_NAMES = frozenset({"get_paint", "get_video", "get_speech"})


def promote_common_tools(direct: list, deferred: list, registry) -> tuple[list, list]:
    """Offer common QQ operations immediately, leaving specialized skills on demand."""
    metadata = getattr(registry, "tool_metadata", {})
    common, remaining = [], []
    for item in deferred:
        module = metadata.get(item.name, {}).get("module") if isinstance(metadata, dict) else None
        if module in _QQ_COMMON_DEFAULT_MODULES or item.name in _QQ_COMMON_DEFAULT_NAMES:
            common.append(item)
        else:
            remaining.append(item)
    return (_merge_named_items(direct, common) if common else direct), remaining


def validate_qq_tool(module: str, name: str) -> None:
    if (
        module in QQ_POLICY_MODULES and name not in PLATFORM_QUERIES.get(module, ())
        and name not in PLATFORM_ARTIFACT_QUERIES.get(module, ()) and name not in REVIEWED_TOOLS
    ):
        raise ValueError(f"Missing QQ tool policy: {module}.{name}")
