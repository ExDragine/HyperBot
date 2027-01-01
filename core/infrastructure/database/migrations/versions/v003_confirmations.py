"""Track confirmed QQ sends until Harness acknowledges them."""
import sqlalchemy as sa
from alembic import op

revision = "003_confirmations"
down_revision = "002_attachment_gc"


def upgrade():
    op.create_table(
        "pending_confirmations",
        sa.Column("trigger_id", sa.Integer(), sa.ForeignKey(
            "qq_session_turns.trigger_message_id", ondelete="CASCADE",
        ), primary_key=True),
        sa.Column("sequences", sa.String(), nullable=False),
        sa.Column("success", sa.Boolean(), nullable=False),
        sa.Column("created_at_ms", sa.Integer(), nullable=False),
        if_not_exists=True,
    )
