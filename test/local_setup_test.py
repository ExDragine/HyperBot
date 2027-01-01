# ruff: noqa: S101
import sqlite3
import tomllib
from contextlib import closing
from pathlib import Path

import pytest
from dotenv import dotenv_values

from core.infrastructure.budget_schema import LEDGER_SCHEMA
from core.infrastructure.database.migrations.versions.v001_baseline import SCHEMA
from scripts import local_setup
from scripts.migrate_legacy import migrate


def put(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value, encoding="utf8")


def old_project(source):
    db = source / "frontier.db"
    source.mkdir(exist_ok=True)
    # Pre-Alembic message and scheduler schema from the single-process release.
    with closing(sqlite3.connect(db)) as conn, conn:
        for sql in SCHEMA:
            conn.execute(sql)
        conn.execute("""INSERT INTO message
            (id, time, platform_key, user_id, role, content, normalized_version, normalized_status,
             source_type, directly_mentions_bot) VALUES (10,1,'platform-7',7,'user','hello',0,'legacy','message',0)""")
        conn.execute("""INSERT INTO taskconfig VALUES
            (4,'daily_news','news',NULL,'plugins.news.scheduler','daily_news','cron','{}',0,60,1,2,NULL,NULL,5,3,2)""")
        for sql in LEDGER_SCHEMA:
            conn.execute(sql)
        conn.execute("INSERT INTO qq_spend VALUES ('one', '0.1', 10, 1, 0, 12)")
        conn.execute("INSERT INTO qq_spend_receipt VALUES ('one', 'r')")
        rel = "cache/sandbox/memory/dm-7/images/a.png"
        conn.execute(
            """INSERT INTO messageattachment
               (msg_time,user_id,workspace_key,kind,source_type,file_name,mime_type,file_size,physical_path,
               virtual_path,created_at,expires_at,metadata_json) VALUES (1,7,'dm-7','image','message','a.png','image/png',1,?,
               '/memory/dm-7/images/a.png',1,2,'{}')""", (rel,),
        )
    with closing(sqlite3.connect(source / "news.db")) as news, news:
        news.execute("CREATE TABLE archive (title TEXT)")
        news.execute("INSERT INTO archive VALUES ('old news')")
    put(source / rel, "a")
    put(source / "cache/sandbox/memory/dm-7/SOUL.md", "note")
    put(source / "cache/sandbox/memory/group-1/SOUL.md", "ignored")
    put(source / "cache/sandbox/workspaces/dm-7/job", "work")
    put(source / "cache/hyperbot/groups/notebooks/1/SOUL.md", "group")
    put(source / "cache/harness-tasks/7/state.json", "{}")
    put(source / ".env", 'NICKNAME=["Local"]\nSUPERUSERS=["7"]\nMILKY_CLIENTS=[{"port":3000}]\nOTHER=private\n')
    put(source / "env.toml", """config_version=2
[models]
advanced_model="demo"
advanced_model_provider="custom"
[providers.custom]
type="openai"
api_key="dummy"
[key]
github_pat="private"
[agent_policy]
whitelist_mode=true
whitelist_group_list=[123]
[dashboard]
password="obsolete"
""")
    return db


@pytest.fixture
def install(tmp_path, monkeypatch):
    for key in local_setup.PATH_KEYS | {"HYPERBOT_STATE_DIR", "ACP_TLS_KEY", "ACP_TLS_CERT"}:
        monkeypatch.delenv(key, raising=False)
    root = tmp_path / "local project"
    root.mkdir()
    for name in (".env.example", "env.toml.example", "news.toml.example"):
        (root / name).write_bytes((Path(__file__).resolve().parents[1] / name).read_bytes())
    return root


def test_split_and_repeat(install, tmp_path):
    source = tmp_path / "legacy"
    old = old_project(source)
    original = old.read_bytes()
    local_setup.setup(install, source, True)
    bot, harness = install / "state/bot", install / "state/harness"
    assert old.read_bytes() == original
    assert (bot / "sandbox/memory/dm-7/images/a.png").read_text() == "a"
    assert not list(bot.rglob("SOUL.md"))
    assert not list(harness.rglob("a.png"))
    assert (harness / "sandbox/memory/dm-7/SOUL.md").read_text() == "note"
    assert (harness / "sandbox/workspaces/dm-7/job").read_text() == "work"
    assert (harness / "hyperbot/groups/notebooks/1/SOUL.md").read_text() == "group"
    assert (harness / "harness-tasks/7/state.json").exists()
    with closing(sqlite3.connect(bot / "frontier.db")) as conn:
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='qq_spend'").fetchone()
        expected = str(Path("state/bot/sandbox/memory/dm-7/images/a.png"))
        assert conn.execute("SELECT physical_path FROM messageattachment").fetchone() == (expected,)
        assert not conn.execute("SELECT * FROM attachment_gc").fetchall()
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone()
        assert conn.execute("SELECT id, content FROM message").fetchone() == (10, "hello")
        assert conn.execute("SELECT job_id, enabled, total_runs FROM taskconfig").fetchone() == ("daily_news", 0, 5)
    with closing(sqlite3.connect(bot / "news.db")) as news:
        assert news.execute("SELECT title FROM archive").fetchone() == ("old news",)
    with closing(sqlite3.connect(harness / "budget.db")) as conn:
        assert conn.execute("SELECT token FROM qq_spend_receipt").fetchone() == ("r",)
    assert "MILKY_CLIENTS" in dotenv_values(install / ".env")
    assert dotenv_values(install / ".env")["HYPERBOT_STATE_DIR"] == "state/bot"
    config = tomllib.loads((install / "env.toml").read_text(encoding="utf8"))
    assert "custom" in config["providers"]
    assert not (install / "certs").exists()
    put(install / "news.toml", "mine")
    local_setup.setup(install)
    assert (install / "news.toml").read_text() == "mine"
    with pytest.raises(FileExistsError):
        local_setup.setup(install, source)


def test_unmapped_attachment_aborts_both(tmp_path, install):
    db = old_project(tmp_path / "old")
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE messageattachment SET physical_path='../unrelated'")
    with pytest.raises(ValueError, match="attachment"):
        migrate(db.parent, install)
    assert not (install / "state").exists()


def test_fresh_install_and_repeat(install):
    local_setup.setup(install)
    assert not (install / "state").exists()
    assert not (install / "certs").exists()
    assert not (install / "dist").exists()
    put(install / "env.toml", "config_version=2")
    local_setup.setup(install)
    assert (install / "env.toml").read_text() == "config_version=2"


def test_container_layout_is_not_partially_imported(install, tmp_path):
    source = tmp_path / "old"
    put(source / "cache/hyperbot.db", "mounted")
    put(source / "cache/sandbox/memory/dm-7/SOUL.md", "note")
    with pytest.raises(ValueError, match="Non-standard database location"):
        local_setup.setup(install, source, False)
    assert not (install / "state").exists()


def test_in_place_migration_preserves_original_environment(install):
    old_project(install)
    env = install / ".env"
    original = env.read_bytes()
    local_setup.setup(install, install)
    assert (install / ".env.pre-migration").read_bytes() == original
    assert dotenv_values(env)["HYPERBOT_STATE_DIR"] == "state/bot"
    assert (install / "state/bot/frontier.db").exists()
    assert (install / "frontier.db").exists()


def test_setup_requires_explicit_migration_for_existing_install(install):
    old_project(install)
    with pytest.raises(ValueError, match="MigrateFrom"):
        local_setup.setup(install)
    assert not (install / "state").exists()
    assert "HYPERBOT_STATE_DIR" not in dotenv_values(install / ".env")


def test_hyperbot_database_and_absolute_attachment(install, tmp_path):
    source = tmp_path / "original"
    db = old_project(source).rename(source / "hyperbot.db")
    rel = "sandbox/memory/dm-7/images/a.png"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE messageattachment SET physical_path=?", (str(source / "cache" / rel),))
    local_setup.setup(install, source, True)
    with closing(sqlite3.connect(install / "state/bot/hyperbot.db")) as conn:
        assert conn.execute("SELECT physical_path FROM messageattachment").fetchone() == (str(Path("state/bot") / rel),)


def test_retry_legacy_migration_ignores_unrelated_root_sandbox(install):
    old_project(install)
    extra = install / "sandbox/memory/dm-7/SOUL.md"
    put(extra, "unrelated")
    env = (install / ".env").read_bytes()
    # The failed setup already created this backup before validating the layout.
    (install / ".env.pre-migration").write_bytes(env)
    local_setup.setup(install, install)
    assert (install / ".env.pre-migration").read_bytes() == env
    assert extra.read_text() == "unrelated"
    assert (install / "state/harness/sandbox/memory/dm-7/SOUL.md").read_text() == "note"
    assert (install / "state/bot/sandbox/memory/dm-7/images/a.png").read_text() == "a"


@pytest.mark.parametrize("is_state", [True, False])
def test_wrong_source_directory_is_rejected(install, tmp_path, is_state):
    source = tmp_path / "old"
    old_project(source)
    if is_state:
        source = source / "state/bot"
        put(source / "sandbox/memory/dm-7/images/a.png", "a")
        put(source / "hyperbot.db", "not a legacy database")
    else:
        source = source / "cache"
    with pytest.raises(ValueError, match="project root"):
        local_setup.setup(install, source)
    assert not (install / "state").exists()


def test_legacy_project_before_first_attachment(install):
    put(install / "env.toml", "config_version=2")
    (install / "sandbox").mkdir()
    with closing(sqlite3.connect(install / "hyperbot.db")) as db, db:
        for sql in SCHEMA:
            db.execute(sql)
    local_setup.setup(install, install)
    assert (install / "state/bot/hyperbot.db").is_file()
    assert (install / "sandbox").is_dir()
