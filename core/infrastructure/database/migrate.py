"""Forward-only upgrades. A failed migration rolls back DDL and the revision stamp."""
from pathlib import Path
from threading import Lock

from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, inspect

from .base import Base
from .schema import validate_tables

_upgrade_lock = Lock()


def upgrade_database(engine: Engine) -> None:
    from . import tasks  # noqa: F401
    from .platform_events import metadata as inbox

    tables = (*Base.metadata.tables.values(), *inbox.tables.values())

    config = Config()
    config.set_main_option("script_location", str(Path(__file__).with_name("migrations")).replace("%", "%%"))
    with _upgrade_lock, engine.begin() as conn:
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        if not inspect(conn).has_table("alembic_version"):
            validate_tables(conn, *tables)
        config.attributes["connection"] = conn
        command.upgrade(config, "head")
        validate_tables(conn, *tables, required=True)
