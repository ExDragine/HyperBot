# ruff: noqa: S101

"""Public host imports and configuration entry points."""

import importlib
from pathlib import Path


def test_host_imports_resolve_to_the_live_implementations():
    from utils import agent_context, agents
    from utils.agents import cognitive, neutral_core, runtime_gateway

    assert agents.ChatEngine is cognitive.ChatEngine
    assert agents.HyperBotCore is neutral_core.HyperBotCore
    assert agents.HyperBotRuntime is runtime_gateway.HyperBotRuntime
    assert agents.AgentContext is agent_context.AgentContext
    assert agents.AgentState is agent_context.AgentState


def test_config_path_override_and_default(monkeypatch, tmp_path):
    from utils import configs

    path = tmp_path / "custom.toml"
    path.write_bytes((tmp_path / "env.toml").read_bytes())
    with monkeypatch.context() as env:
        env.setenv("HYPERBOT_CONFIG", str(path))
        overridden = importlib.reload(configs).CONFIG_PATH
        assert overridden == path
    default = importlib.reload(configs).CONFIG_PATH
    assert default == Path("env.toml")


def test_news_config_and_database_paths(monkeypatch, tmp_path):
    from plugins.news.scheduler import context

    path = tmp_path / "custom.toml"
    path.write_text('[news]\nboard = "test"\n', encoding="utf-8")
    db = tmp_path / "custom.db"
    monkeypatch.setenv("HYPERBOT_NEWS_CONFIG", str(path))
    monkeypatch.setenv("HYPERBOT_NEWS_DB", str(db))
    cfg, repo, _ = context()
    assert cfg.board == "test" and Path(repo.path) == db
