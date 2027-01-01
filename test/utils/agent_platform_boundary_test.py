# ruff: noqa: S101
"""Guard the boundary between the Agent Core and platform integrations.

The Agent Core and compatibility bridge now use only standard-library logging
and neutral protocol values.  Keeping this scan in AST space catches imports
hidden behind ``TYPE_CHECKING`` or function bodies before those modules are
imported by a test.
"""

from __future__ import annotations

import ast
from importlib.util import resolve_name
from pathlib import Path

_FORBIDDEN_MODULE_ROOTS = (
    "nonebot",
    "nonebot_plugin_alconna",
    "plugins",
    "core.adapters.milky.alconna",
    "core.adapters.milky.command_cards",
    "core.adapters.milky.message",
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
        if node.level:
            module = resolve_name(module, ".".join(relative_path.parent.parts))
        for alias in node.names:
            imported_symbol = alias.asname or alias.name
            qualified = f"{module}.{alias.name}"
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
    protocol_root = root / "core/contracts"
    paths = sorted(protocol_root.rglob("*.py"))
    paths.append(root / "core/application/orchestration.py")
    forbidden = (*_FORBIDDEN_MODULE_ROOTS, "pydantic_ai", "pydantic_ai_harness", "core.runtime", "core.infrastructure.database", "tools")
    violations = [item for path in paths for item in _scan_imports(path, root=root, forbidden=forbidden)]
    assert not violations, _format_violations(violations)


def test_qq_orchestration_uses_ports_instead_of_transport_or_model_implementations():
    """Prepared turns may depend on storage types but must not construct a transport or Agent."""

    root = Path(__file__).resolve().parents[2]
    forbidden = (
        *_FORBIDDEN_MODULE_ROOTS, "pydantic_ai", "pydantic_ai_harness", "core.runtime.cognitive",
        "core.runtime.runtime_gateway", "core.runtime.pydantic_runtime", "core.adapters",
    )
    for name in ("qq_request.py", "qq_orchestration.py", "session_admission.py"):
        violations = _scan_imports(
            root / "core/application/qq" / name, root=root, forbidden=forbidden,
            symbols=frozenset({"UniMessage", "get_bot", "ChatEngine", "HyperBotRuntime", "HyperBotCore", "MessageEvent"}),
        )
        assert not violations, _format_violations(violations)


def test_harness_and_registered_tools_do_not_import_the_transport():
    """QQ service access is injected. Only the delivery adapter constructs native segments."""

    root = Path(__file__).resolve().parents[2]
    paths = [root / "core/infrastructure/http_client.py"]
    for folder in ("core/runtime", "core/providers", "core/capabilities", "skills", "tools"):
        paths.extend(sorted((root / folder).rglob("*.py")))
    violations = _scan_paths(paths, root=root)
    assert not violations, _format_violations(violations)


def test_dependencies_respect_application_and_storage_boundaries():
    root = Path(__file__).resolve().parents[2]
    host = ("nonebot", "nonebot_plugin_alconna", "nonebot_plugin_apscheduler", "plugins",
            "core.adapters", "core.bootstrap")
    worker_only = ("core.runtime", "core.bridge.worker", "core.bridge.operations", "pydantic_ai_harness")
    boundaries = {
        "core/contracts": (*host, "core.bridge", "acp", "core.application", "core.infrastructure", "core.providers",
                                "core.decision", "core.capabilities", "core.runtime", "tools",
                                "sqlmodel", "sqlalchemy", "sqlite3", "apscheduler"),
        "core/application": (
            *host, "core.bridge", "acp", "core.runtime", "core.providers", "core.infrastructure", "core.capabilities",
            "core.decision", "tools", "sqlmodel", "sqlalchemy", "sqlite3", "pydantic_ai", "pydantic_ai_harness",
            "apscheduler", "importlib",
        ),
        "core/runtime": (*host, "core.infrastructure.database"),
        "core/adapters": worker_only,
        "core/bootstrap": worker_only,
        "plugins": worker_only,
        "core/adapters/milky": ("core.runtime", "pydantic_ai", "pydantic_ai_harness"),
        "core/providers": (*host, "core.infrastructure.database"),
        "tools": (*host, "core.infrastructure.database", "core.runtime"),
        "skills": (*host, "core.infrastructure.database", "core.runtime"),
        "core/infrastructure/database": (*host, "core.runtime", "apscheduler"),
    }
    violations = []
    for folder, forbidden in boundaries.items():
        paths = sorted((root / folder).rglob("*.py"))
        assert paths, folder
        for path in paths:
            violations.extend(_scan_imports(path, root=root, forbidden=forbidden, symbols=frozenset()))
    clockwork = {
        "core/infrastructure/database/task_repository.py": ("core.application.tasks", "core.infrastructure.configs"),
        "core/adapters/scheduler/apscheduler.py": (
            "core.application.tasks", "core.infrastructure", "sqlalchemy", "sqlite3", "nonebot", "plugins",
        ),
        "core/adapters/scheduler/dispatch.py": ("core.infrastructure.database", "apscheduler", "sqlalchemy"),
    }
    for name, forbidden in clockwork.items():
        violations.extend(_scan_imports(root / name, root=root, forbidden=forbidden, symbols=frozenset()))
    for path in (root / "core/bridge").glob("*.py"):
        forbidden = host if path.stem in {"worker", "operations"} else worker_only
        violations.extend(_scan_imports(path, root=root, forbidden=forbidden, symbols=frozenset()))
    for path in (root / "plugins").rglob("*.py"):
        owner = path.relative_to(root).parts[1]
        siblings = tuple(f"plugins.{p.name}" for p in (root / "plugins").iterdir()
                         if p.name != owner and (p / "__init__.py").is_file())
        violations.extend(_scan_imports(path, root=root, forbidden=siblings, symbols=frozenset()))
    assert not violations, _format_violations(violations)
