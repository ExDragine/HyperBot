"""Bind the entry point's authorized tools to the read-only Harness skill catalog."""

from dataclasses import replace
from functools import lru_cache

import yaml
from pydantic_ai import messages as pai
from pydantic_ai.capabilities import AbstractCapability, Capability, on_event
from pydantic_ai_harness import Skills
from pydantic_ai_harness.file_system import FileReadEvent, ReadFileReturnPart
from pydantic_ai_harness.skills import SkillDefinition

from core.contracts.transcript import TurnMessage

from .harness_controls import report_skipped_skills
from .pydantic_tools import LocalFunctionToolset


@lru_cache(maxsize=128)
def _declared_tools(frontmatter: bytes) -> frozenset[str]:
    """Cache static names only. A turn must still intersect its authorized tools."""
    header = yaml.safe_load(frontmatter.decode("utf-8"))
    metadata = header.get("metadata") if isinstance(header, dict) else None
    names = metadata.get("include_tools") if isinstance(metadata, dict) else None
    return frozenset(names.split()) if isinstance(names, str) else frozenset()


def _tool_names(manifest: bytes, turn) -> list[str]:
    # include_tools is a HyperBot extension. Use exactly the bytes Skills scanned.
    raw = manifest.removeprefix(b"\xef\xbb\xbf")
    end = raw.find(b"\n---", 3)
    if not raw.startswith(b"---") or end < 0:
        return []
    return sorted(_declared_tools(raw[3:end]).intersection(turn.registry).difference(turn.tools))


class _SkillAccess(AbstractCapability):
    """Bridge successful file reads to the same SDK loads as load_capability."""

    def __init__(self, paths: dict[str, str], deferred: set[str]):
        self.paths = paths
        self.deferred = deferred
        self.pending: set[str] = set()

    async def before_run(self, ctx):
        # A paused Conversation can carry loads from the previous QQ turn.
        for name in sorted(ctx.loaded_capability_ids.intersection(self.deferred)):
            ctx.unload_capability(name)

    @on_event(FileReadEvent)
    async def read(self, ctx, event):
        if event.tool_name == "read_file":
            path = await ctx.workspace.resolve(event.path, base=event.root_dir)
            if name := self.paths.get(path):
                self.pending.add(name)

    async def before_model_request(self, ctx, request_context):
        # FileReadEvent is dispatched outside tool execution. The next request
        # is the first legal load point and never authorizes a sibling call.
        for name in sorted(self.pending):
            ctx.load_capability(name)
        self.pending.clear()
        return request_context


def project_skill_reads(request: pai.ModelRequest, bodies: dict[str, str]):
    """Omit a duplicate skill body only while the provider sees the complete file receipt."""
    # A read queues a code load. A model's load_capability call has no such
    # delta. After compaction the SDK can restate the load without the receipt.
    loaded = {name for part in request.parts if isinstance(part, pai.CapabilityLoadDeltaPart) for name in part.loaded}
    if not loaded:
        return request
    # The SDK numbers lines in text-file results. Partial, truncated or
    # differently formatted receipts must keep the canonical instructions.
    reads = [
        "\n".join(line.partition("\t")[2] for line in part.content.splitlines())
        for part in request.parts if isinstance(part, ReadFileReturnPart) and isinstance(part.content, str)
    ]
    sources = {
        pai.CapabilityInstructionSource(id=name) for name in loaded
        if (body := bodies.get(name)) and any(body in read for read in reads)
    }
    if not sources:
        return request
    return replace(request, parts=[
        part for part in request.parts
        if not (isinstance(part, pai.InstructionDeltaPart) and part.id and part.id.source in sources and part.content)
    ])


def _pin(turn, skill: SkillDefinition):
    turn.state["messages"].append(TurnMessage(
        role="user", content=f'<skill name="{skill.name}" path="{skill.path}">\n{skill.render()}\n</skill>',
        context_source="pinned_skill",
    ))


async def skill_capabilities(turn, workspace, scanner=None, *, excluded_prefixes: tuple[str, ...] = ()):
    """Use the SDK catalog for discovery, validation, scanning and rendering."""
    skills = Skills("/skills", include=None if turn.local_enabled else turn.pins, scanner=scanner)
    catalog = await skills.load(workspace)
    report_skipped_skills(catalog)
    capabilities = []
    paths = {}
    instructions_only = set()
    for skill in catalog.skills:
        # Suppressed platform skills must not reappear as instruction-only skills.
        pinned = skill.name in turn.pins
        if skill.name.startswith(excluded_prefixes) or (not pinned and not skill.model_invocable):
            continue
        manifest = workspace.scanned_manifest(skill.path)
        if manifest is None:
            continue
        if pinned:
            _pin(turn, skill)
        names = _tool_names(manifest, turn) if turn.local_enabled else []
        if not names:
            if not pinned:
                instructions_only.add(skill.name)
            continue
        # The SDK Skills capability provides instructions only. A tool-bearing
        # skill owns both the tools and the instructions under a single id.
        description = " ".join(filter(None, (skill.description, skill.when_to_use)))
        capabilities.append(Capability(
            id=skill.name, description=description.replace("\n", "\n  "),
            instructions=None if pinned else skill.render(), defer_loading=not pinned,
            toolsets=[LocalFunctionToolset((turn.registry[name] for name in names), turn, id=skill.name)],
        ))
        if not pinned:
            paths[skill.path] = skill.name
            turn.skill_bodies[skill.name] = skill.body
    if instructions_only:
        capabilities.append(Skills("/skills", include=instructions_only, scanner=scanner))
    if paths or instructions_only:
        capabilities.append(_SkillAccess(paths, instructions_only.union(paths.values())))
    return capabilities
