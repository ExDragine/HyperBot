"""Keep failed file removals available for the next cleanup pass."""
import sqlalchemy as sa
from alembic import op

revision = "002_attachment_gc"
down_revision = "001_bot"


def upgrade():
    op.create_table("attachment_gc", sa.Column("physical_path", sa.String(), primary_key=True), if_not_exists=True)
