# ruff: noqa: S101
"""Guard the boundary between the Agent Core and platform integrations.

The Agent Core and compatibility bridge now use only standard-library logging
and neutral protocol values.  Keeping this scan in AST space catches imports
hidden behind ``TYPE_CHECKING`` or function bodies before those modules are
imported by a test.
"""

from __future__ import annotations

import ast
from pathlib import Path

_FORBIDDEN_MODULE_ROOTS = (
    "nonebot",
    "nonebot_plugin_alconna",
    "plugins",
    "utils.alconna",
    "utils.command_cards",
    "utils.message",
)
_FORBIDDEN_SYMBOLS = frozenset({"UniMessage", "get_bot", "MessageDatabase"})


def _is_forbidden_module(module: str, roots: tuple[str, ...]) -> bool:
    """Return whether an imported module belongs to a platform-only package."""

    return any(module == root or module.startswith(f"{root}.") for root in roots)


def _scan_imports(
    path: Path, *, root: Path, forbidden: tuple[str, ...] = _FORBIDDEN_MODULE_ROOTS,
    symbols: frozenset[str] = _FORBIDDEN_SYMBOLS,
) -> list[str]:
    """Return stable, human-readable violations found in one Python file."""

    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    relative_path = path.relative_to(root)
    violations: list[str] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_name = alias.name
                imported_symbol = alias.asname or imported_name.rsplit(".", maxsplit=1)[-1]
                if _is_forbidden_module(imported_name, forbidden):
                    violations.append(f"{relative_path}:{node.lineno}: import {imported_name}")
                elif imported_symbol in symbols:
                    violations.append(f"{relative_path}:{node.lineno}: import symbol {imported_symbol}")
            continue

        if not isinstance(node, ast.ImportFrom):
            continue

        module = ("." * node.level) + (node.module or "")
        for alias in node.names:
            imported_symbol = alias.asname or alias.name
            qualified = f"{module}.{alias.name}" if node.module else f"{module}{alias.name}"
            if _is_forbidden_module(qualified, forbidden) or alias.name in symbols or imported_symbol in symbols:
                violations.append(f"{relative_path}:{node.lineno}: from {module} import {alias.name}")

    return violations


def _scan_paths(paths: list[Path], *, root: Path) -> list[str]:
    violations: list[str] = []
    for path in paths:
        violations.extend(_scan_imports(path, root=root))
    return violations


def _format_violations(violations: list[str]) -> str:
    return "Agent Core platform imports found:\n" + "\n".join(f"- {item}" for item in violations)


def test_agent_protocol_import_boundary_is_clean():
    """The application contract must stay independent of both SDKs and the runtime."""

    root = Path(__file__).resolve().parents[2]
    protocol_root = root / "utils" / "agent_protocol"
    paths = sorted(protocol_root.rglob("*.py"))
    paths.append(root / "utils" / "agent_orchestration.py")
    forbidden = (*_FORBIDDEN_MODULE_ROOTS, "pydantic_ai", "pydantic_ai_harness", "utils.agents", "utils.database", "tools")
    violations = [item for path in paths for item in _scan_imports(path, root=root, forbidden=forbidden)]
    assert not violations, _format_violations(violations)


def test_qq_orchestration_uses_ports_instead_of_transport_or_model_implementations():
    """Prepared turns may depend on storage types but must not construct a transport or Agent."""

    root = Path(__file__).resolve().parents[2]
    forbidden = (
        *_FORBIDDEN_MODULE_ROOTS, "pydantic_ai", "pydantic_ai_harness", "utils.agents.cognitive",
        "utils.agents.runtime_gateway", "utils.agents.pydantic_runtime", ".handlers", ".adapters.milky_services",
    )
    for name in ("qq_request.py", "qq_orchestration.py", "session_admission.py"):
        violations = _scan_imports(
            root / "plugins" / "agent" / name, root=root, forbidden=forbidden,
            symbols=frozenset({"UniMessage", "get_bot", "ChatEngine", "HyperBotRuntime", "HyperBotCore", "MessageEvent"}),
        )
        assert not violations, _format_violations(violations)


def test_harness_and_registered_tools_do_not_import_the_transport():
    """QQ service access is injected. Only the delivery adapter constructs native segments."""

    root = Path(__file__).resolve().parents[2]
    paths = [
        root / "utils" / name
        for name in ("agent_context.py", "agent_files.py", "http_client.py", "tool_helpers.py", "tool_registry.py")
    ]
    for folder in ("utils/agents", "utils/providers", "skills", "tools"):
        paths.extend(sorted((root / folder).rglob("*.py")))
    violations = _scan_paths(paths, root=root)
    assert not violations, _format_violations(violations)
