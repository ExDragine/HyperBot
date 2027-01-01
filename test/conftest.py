# ruff: noqa: S101

import importlib
import importlib.machinery
import importlib.util
import os
import sys
import tempfile
from pathlib import Path

import pytest

from .stubs.install import install_all_third_party_stubs

install_all_third_party_stubs()
os.environ.setdefault("NICKNAME", '["HyperBot"]')
_tools_dir = Path(__file__).resolve().parents[1] / "tools"
_collection_env = pytest.StashKey[tuple[pytest.MonkeyPatch, tempfile.TemporaryDirectory]]()


@pytest.fixture
def offline_agent_eval(monkeypatch):
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")


def pytest_configure(config):
    try:
        from nonebug import NONEBOT_INIT_KWARGS
    except Exception:
        return

    config.stash.setdefault(
        NONEBOT_INIT_KWARGS,
        {
            "driver": "nonebot.drivers.fastapi:Driver",
            "log_level": "WARNING",
        },
    )

    config.stash[NONEBOT_INIT_KWARGS]["driver"] = "nonebot.drivers.fastapi:Driver"
    try:
        from nonebug import NONEBOT_START_LIFESPAN
    except Exception as exc:
        config.stash["nonebug_start_lifespan_import_error"] = exc
    else:
        config.stash[NONEBOT_START_LIFESPAN] = False

    import nonebot
    import nonebot.plugin.load as plugin_load

    plugin_load.__dict__["require"] = lambda *_args, **_kwargs: None
    nonebot.__dict__["require"] = plugin_load.require
    try:
        nonebot.init(**config.stash[NONEBOT_INIT_KWARGS])
    except Exception as exc:
        config.stash["nonebot_init_error"] = exc


def pytest_sessionstart(session):
    temporary_dir = tempfile.TemporaryDirectory(prefix="hyperbot-test-collection-", ignore_cleanup_errors=True)
    monkeypatch = pytest.MonkeyPatch()
    session.config.stash[_collection_env] = monkeypatch, temporary_dir
    for key in (
        "HYPERBOT_CONFIG", "HYPERBOT_NEWS_CONFIG", "HYPERBOT_NEWS_DB", "HYPERBOT_TOKENIZER_JSON",
        "HYPERBOT_DB_DIR",
    ):
        monkeypatch.delenv(key, raising=False)
    _ensure_env_file(monkeypatch, Path(temporary_dir.name))

    import nonebot
    import nonebot.plugin.load as plugin_load

    plugin_load.__dict__["require"] = lambda *_args, **_kwargs: None
    nonebot.__dict__["require"] = plugin_load.require


def pytest_sessionfinish(session):
    monkeypatch, temporary_dir = session.config.stash[_collection_env]
    monkeypatch.undo()
    temporary_dir.cleanup()


_repo_root = Path(__file__).resolve().parents[1]
if str(_repo_root) not in sys.path:
    sys.path.insert(0, str(_repo_root))


def _ensure_env_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    monkeypatch.delenv("OPENAI_API_BASE", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.setenv("NICKNAME", '["HyperBot"]')
    env_path = tmp_path / "env.toml"
    env_path.write_text(
        """
config_version = 2

[models]
basic_model = "gpt-4o-mini"
advanced_model = "gpt-4"
paint_model = "gpt-4-vision"

[providers.openai]
type = "openai"
api_mode = "responses"
base_url = "https://example.com"
api_key = "sk-test"

[providers.google]
type = "google"
api_key = "ggl-test"

[providers.anthropic]
type = "anthropic"
api_key = "ant-test"

[key]
nasa_api_key = "nasa-test"
github_pat = "ghp-test"

[agent]
reasoning_effort = "none"

[storage]
query_message_numbers = 5

""",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def mcp_client(monkeypatch):
    from core.capabilities import mcp_client

    monkeypatch.setattr(mcp_client, "_native_servers", None)
    return mcp_client


@pytest.fixture
def load_tool_module(monkeypatch: pytest.MonkeyPatch):
    """Load one tool module in isolation without running tool discovery."""
    tools_pkg = sys.modules.get("tools")
    if tools_pkg is None:
        tools_pkg = importlib.util.module_from_spec(importlib.machinery.ModuleSpec("tools", None))
        monkeypatch.setitem(sys.modules, "tools", tools_pkg)
    monkeypatch.setattr(tools_pkg, "__path__", [str(_tools_dir)], raising=False)

    def _load(module_name: str, *, skill: str | None = None):
        if skill is None and module_name in {"paint", "video"}:
            from test.configuration import overrides

            monkeypatch.setattr(overrides(), f"{module_name.upper()}_MODEL", "offline")
        if skill is None and module_name == "paint":
            from core.infrastructure.media import paint_service

            monkeypatch.setattr(paint_service, "agent_paint_rate_limiter", paint_service.PaintRateLimiter())
        if skill is None:
            package_name = "tools"
            package = tools_pkg
            module_dir = _tools_dir
        else:
            package_name = f"skills.{skill}.tools"
            package = importlib.import_module(package_name)
            module_dir = _tools_dir.parent / "skills" / skill / "tools"
        qualified_name = f"{package_name}.{module_name}"
        module_path = module_dir / f"{module_name}.py"
        spec = importlib.util.spec_from_file_location(qualified_name, module_path)
        if spec is None or spec.loader is None:
            raise ImportError(f"Cannot load tool module {module_name!r} from {module_path}")
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, qualified_name, module)
        monkeypatch.setattr(package, module_name, module, raising=False)
        spec.loader.exec_module(module)
        return module

    return _load


@pytest.fixture(autouse=True)
def reset_env_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    _ensure_env_file(monkeypatch, tmp_path)
    repo_root = Path(__file__).resolve().parents[1]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    import nonebot
    import nonebot.plugin.load as plugin_load

    def safe_require(name, *_args, **_kwargs):
        if name == "nonebot_plugin_apscheduler":
            return None
        return plugin_load.load_plugin(name)

    from core.bootstrap.services import BotServices, configure_milky

    monkeypatch.setattr(nonebot.get_driver(), "_hyperbot_services", BotServices(), raising=False)
    configure_milky()
    monkeypatch.setattr(plugin_load, "require", safe_require)
    monkeypatch.setattr(nonebot, "require", safe_require)
    from core.infrastructure.configs import RuntimeConfig, config_scope
    from test.configuration import Overrides

    with config_scope(Overrides(RuntimeConfig.load())):
        yield
