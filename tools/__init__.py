import importlib
import pkgutil
from collections.abc import Iterator
from functools import cache
from pathlib import Path
from typing import cast

from utils.ens_gate import _ens_prefix
from utils.providers import provider_tools
from utils.providers.deepseek.web import TOOL_NAMES as DEEPSEEK_SEARCH_TOOLS
from utils.providers.deepseek.web import deepseek_search_available
from utils.qq_services import BROAD_QQ_CAPABILITIES, QQ_MODULE_CAPABILITIES, QQ_TOOL_MODULES
from utils.tool_registry import (
    PLATFORM_ARTIFACT_QUERIES,
    PLATFORM_QUERIES,
    QQ_TOOL_NAMES,
    REVIEWED_TOOLS,
    LocalQuery,
    NamedTool,
    ToolSpec,
)

_EXCLUDED_MODULES = {"__init__", "mcp_client"}

_ALL_TOOL_GROUPS = ("main", "skills", "restricted")

_RESTRICTED_TOOL_MODULES = frozenset({"webpage_screenshot", "webpage_recording"})

# Only approved functions in a skill can run as conversational queries.
# Mixed modules (e.g. radar and space_weather) also produce delivery artifacts.
_SKILL_QUERIES = {
    ("astronomy", "comet"): frozenset({"comet_information", "comet_list"}),
    ("astronomy", "rocket"): frozenset({"get_launches"}),
    ("divination", "iching"): frozenset({"iching_divination", "list_iching_hexagrams", "get_hexagram_detail"}),
    ("divination", "tarot"): frozenset({"tarot_reading", "list_tarot_spreads"}),
    ("space-weather", "mars_weather"): frozenset({"mars_weather"}),
    ("space-weather", "space_weather"): frozenset({"solar_flare", "realtime_solarwind", "soho_realtime_solarwind"}),
    ("weather-hazards", "earthquake"): frozenset({"get_china_earthquake", "get_usgs_significant_earthquakes"}),
    ("weather-hazards", "radar"): frozenset({"get_available_china_radar_areas"}),
}

_QQ_POLICY_MODULES = (
    QQ_TOOL_MODULES | frozenset(PLATFORM_QUERIES)
    | frozenset(PLATFORM_ARTIFACT_QUERIES) | {"reminder"}
)
_QQ_SKILLS = {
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


def _module_tools(name: str, package: str | None = None) -> Iterator[NamedTool]:
    module = importlib.import_module(name, package=package)
    from pydantic_ai import Tool

    for item in vars(module).values():
        if isinstance(item, (ToolSpec, Tool)):
            yield item


def _discover_skill_tools(skills_dir: Path) -> Iterator[tuple[str, str, NamedTool]]:
    for tools_dir in sorted(skills_dir.glob("*/tools")):
        if not tools_dir.with_name("SKILL.md").is_file():
            continue
        skill = tools_dir.parent.name
        for module in pkgutil.iter_modules([str(tools_dir)]):
            if module.name.startswith("_"):
                continue
            for tool in _module_tools(f"skills.{skill}.tools.{module.name}"):
                yield skill, module.name, tool


def _discover_tools(*, include_qq: bool = True) -> tuple[
    dict[str, list[NamedTool]],
    dict[str, dict[str, object]],
]:
    """收集普通工具、领域技能工具和 Provider 工具。"""
    tools_dir = Path(__file__).parent
    grouped_tools: dict[str, list[NamedTool]] = {group: [] for group in _ALL_TOOL_GROUPS}
    tool_metadata: dict[str, dict[str, object]] = {}

    def register(tool: NamedTool, group: str, **metadata: object):
        if tool.name in tool_metadata:
            raise ValueError(f"Duplicate local tool name: {tool.name}")
        grouped_tools[group].append(tool)
        tool_metadata[tool.name] = {"group": group, **metadata}

    for mod_info in pkgutil.iter_modules([str(tools_dir)]):
        if mod_info.name in _EXCLUDED_MODULES or (not include_qq and mod_info.name in _QQ_POLICY_MODULES):
            continue
        group = "restricted" if mod_info.name in _RESTRICTED_TOOL_MODULES else "main"
        for tool in _module_tools(f".{mod_info.name}", __package__):
            if mod_info.name in _QQ_POLICY_MODULES and (
                tool.name not in PLATFORM_QUERIES.get(mod_info.name, ())
                and tool.name not in PLATFORM_ARTIFACT_QUERIES.get(mod_info.name, ())
                and tool.name not in REVIEWED_TOOLS
            ):
                raise ValueError(f"Missing QQ tool policy: {mod_info.name}.{tool.name}")
            register(
                tool, group, module=mod_info.name,
                platform="qq" if mod_info.name in QQ_MODULE_CAPABILITIES else None,
                required_capabilities=QQ_MODULE_CAPABILITIES.get(mod_info.name, frozenset()),
            )

    for skill, module, tool in _discover_skill_tools(tools_dir.parent / "skills"):
        register(tool, "skills", module=module, skill=skill)

    for tool, read_only in provider_tools(include_qq=include_qq):
        if include_qq or tool.name not in QQ_TOOL_NAMES:
            register(tool, "main", read_only=read_only)

    return grouped_tools, tool_metadata


class ModuleTools:
    def __init__(self, *, include_qq: bool = True):
        (
            self.subagent_tools,
            self.tool_metadata,
        ) = _discover_tools(include_qq=include_qq)

        self._registered_tools = {
            tool.name: tool for group in ("main", "skills") for tool in self.subagent_tools[group]
        }

    async def native_toolsets(self, reserved: set[str]) -> list:
        from .mcp_client import native_mcp_toolsets

        return await native_mcp_toolsets(reserved.union(self.tool_metadata, QQ_TOOL_NAMES))

    @property
    def restricted_tools(self):
        return self.subagent_tools.get("restricted", [])

    @property
    def skill_tools(self) -> list[NamedTool]:
        """Return domain tools eligible for disclosure in the current turn."""
        professional_ens = _ens_prefix.get() == "vep"
        return [
            tool for tool in self.subagent_tools["skills"]
            if tool.name != "ens_professional" or professional_ens
        ]

    def _capability_allows(self, tool: NamedTool, capabilities: frozenset[str]) -> bool:
        """Return whether a tool is available to an explicit adapter context.

        Common tools have no required capabilities and remain available to all
        platforms.  Platform tools declare a capability at module discovery
        time.  Broad QQ capabilities are useful for the legacy QQ adapter,
        while a scoped capability (for example ``qq:message``) exposes only
        that tool family.
        """

        if not capabilities:
            return True
        metadata = self.tool_metadata.get(getattr(tool, "name", ""), {})
        required = cast("frozenset[str]", metadata.get("required_capabilities") or frozenset())
        if not required:
            return True
        if BROAD_QQ_CAPABILITIES & capabilities and metadata.get("platform") == "qq":
            return True
        return bool(required & capabilities)

    def _filtered_main_tools(self, capabilities: frozenset[str]) -> list[NamedTool]:
        search_available = deepseek_search_available()
        return [
            tool for tool in self.subagent_tools["main"]
            if self._capability_allows(tool, capabilities)
            and (tool.name not in DEEPSEEK_SEARCH_TOOLS or search_available)
        ]

    def direct_tools_for(self, capabilities: frozenset[str]) -> list[NamedTool]:
        """Return direct tools visible in an explicit capability context."""

        return self._filtered_main_tools(capabilities)

    @property
    def direct_tools(self):
        """Return regular Agent tools, including network search and page reading."""
        return self._filtered_main_tools(frozenset())

    def split_qq_tools(self, tools):
        """Partition an already capability-filtered snapshot, preserving injected tools."""
        deferred, direct = [], []
        for tool in tools:
            module = self.tool_metadata.get(tool.name, {}).get("module")
            target = deferred if self._registered_tools.get(tool.name) is tool and module in _QQ_SKILLS else direct
            target.append(tool)
        return direct, deferred

    def is_read_only_tool(self, tool: NamedTool) -> bool:
        """Classify registered query objects without trusting name prefixes alone."""
        if self._registered_tools.get(tool.name) is not tool:
            return False
        if isinstance(tool, ToolSpec):
            if tool.returns_artifact:
                return False
        elif not isinstance(tool, LocalQuery):
            return False
        metadata = self.tool_metadata.get(tool.name, {})
        module = str(metadata.get("module", ""))
        if metadata.get("group") == "skills":
            return tool.name in _SKILL_QUERIES.get((str(metadata["skill"]), module), ())
        return (
            metadata.get("read_only") is True
            or (module == "monty" and tool.name == "monty_calculate")
            or (module == "deepseek_search" and tool.name in DEEPSEEK_SEARCH_TOOLS)
            or tool.name in PLATFORM_QUERIES.get(module, ())
        )


@cache
def standalone_tools() -> ModuleTools:
    """Discover common tools without importing any QQ tool module."""
    return ModuleTools(include_qq=False)


_AGENT_TOOLS: ModuleTools | None = None


def __getattr__(name):
    if name == "agent_tools":
        global _AGENT_TOOLS
        if _AGENT_TOOLS is None:
            _AGENT_TOOLS = ModuleTools()
        return _AGENT_TOOLS
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
