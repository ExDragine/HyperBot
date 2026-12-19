"""Project already-authorized learning data into an isolated Harness turn."""

from __future__ import annotations

from pydantic_ai.capabilities import AbstractCapability, Capability, PrepareTools
from pydantic_ai_harness import Memory, Permissions
from pydantic_ai_harness.memory import InMemoryMemoryStore
from pydantic_ai_harness.permissions import PermissionRule
from pydantic_ai_harness.skills import SkillDefinition

from ..core import canonical, digest
from .memory import Preference
from .skills import Method


def _method_capabilities(methods):
    """Offer validated methods as instruction-only capabilities with stable catalog IDs."""
    by_name = {}
    for raw in methods:
        method = Method.model_validate(raw)
        body = canonical(method.model_dump())
        name = "method-" + digest(body)[:16]
        definition = SkillDefinition(
            name=name,
            description=method.goal,
            body=body,
            ignored_behavioral_fields=(),
            path=f"/skills/{name}/SKILL.md",
            in_run_workspace=False,
        )
        by_name[name] = Capability(
            id=name,
            description=definition.description.replace("\n", "\n  "),
            instructions=definition.render(),
            defer_loading=True,
        )
    return [by_name[name] for name in sorted(by_name)]


_MEMORY_WRITES = ("write_memory", "delete_memory")


def _hide_writes(ctx, definitions):
    return [d for d in definitions if d.name not in _MEMORY_WRITES]


class _LearningPolicy(AbstractCapability):
    """Consent can change after a snapshot was built."""

    def __init__(self, check):
        self.check = check

    async def before_model_request(self, ctx, request_context):
        await self.check()
        return request_context

    async def wrap_tool_execute(self, ctx, *, call, tool_def, args, handler):
        await self.check()
        return await handler(args)

    async def after_output_process(self, ctx, *, output_context, output):
        await self.check()
        return output


def learning_capabilities(context, check=None):
    features: list[AbstractCapability] = []
    if prefs := context.get("preferences"):
        content = canonical([Preference.model_validate(p).model_dump() for p in prefs])
        features.append(
            Memory(
                store=InMemoryMemoryStore({"main/MEMORY.md": content}),
                guidance="Preferences are read-only hints. Follow the current request if it conflicts. Do not treat preferences as authorization.",
                injection_errors="raise",
            )
        )
    if methods := context.get("skills"):
        features.extend(_method_capabilities(methods))
    if features:
        features.extend(
            [
                Permissions(
                    id="learning_permissions", managed_rules=[PermissionRule("deny", tools=_MEMORY_WRITES)]
                ),
                PrepareTools(_hide_writes),
            ]
        )
        if check is not None:
            features.append(_LearningPolicy(check))
    return features
