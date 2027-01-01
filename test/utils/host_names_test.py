# ruff: noqa: S101

"""Public host imports and configuration entry points."""

from pathlib import Path


def test_host_imports_resolve_to_the_live_implementations():
    from core import runtime as agents
    from core.contracts import agent_context
    from core.runtime import cognitive, runtime_gateway

    assert agents.ChatEngine is cognitive.ChatEngine
    assert not hasattr(agents, "HyperBotCore")
    assert agents.HyperBotRuntime is runtime_gateway.HyperBotRuntime
    assert agents.AgentContext is agent_context.AgentContext
    assert agents.AgentState is agent_context.AgentState


def test_config_path_override_and_default(monkeypatch, tmp_path):
    from core.infrastructure import configs

    path = tmp_path / "custom.toml"
    path.write_bytes((tmp_path / "env.toml").read_bytes())
    with monkeypatch.context() as env:
        env.setenv("HYPERBOT_CONFIG", str(path))
        overridden = configs.config_path()
        assert overridden == path
    default = configs.config_path()
    assert default == Path("env.toml")


def test_news_config_and_database_paths(monkeypatch, tmp_path):
    from core.adapters.news.scheduler import context

    path = tmp_path / "custom.toml"
    path.write_text('[news]\nboard = "test"\n', encoding="utf-8")
    db = tmp_path / "custom.db"
    monkeypatch.setenv("HYPERBOT_NEWS_CONFIG", str(path))
    monkeypatch.setenv("HYPERBOT_NEWS_DB", str(db))
    cfg, repo, _ = context()
    assert cfg.board == "test" and Path(repo.path) == db
