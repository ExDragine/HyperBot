"""Freeze the supported pre-Alembic SQLite schema, including the event inbox."""
from alembic import op

revision = "001_bot"
down_revision = None


def upgrade():
    for sql in SCHEMA:
        op.execute(sql)


SCHEMA = (
    """CREATE TABLE IF NOT EXISTS group_settings ( id INTEGER NOT NULL, group_id INTEGER NOT NULL, "key" VARCHAR NOT NULL, value VARCHAR NOT NULL, updated_at INTEGER NOT NULL, PRIMARY KEY (id) )""",
    """CREATE INDEX IF NOT EXISTS ix_group_settings_group_id ON group_settings (group_id)""",
    """CREATE INDEX IF NOT EXISTS ix_group_settings_key ON group_settings ("key")""",
    """CREATE TABLE IF NOT EXISTS message ( id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, time INTEGER NOT NULL, platform_key VARCHAR, parent_message_id INTEGER, msg_id INTEGER, user_id INTEGER NOT NULL, group_id INTEGER, user_name VARCHAR, role VARCHAR NOT NULL, content VARCHAR NOT NULL, model_content VARCHAR, raw_segments_json VARCHAR, normalized_version INTEGER NOT NULL, normalized_status VARCHAR NOT NULL, source_type VARCHAR NOT NULL, parent_msg_id INTEGER, parent_msg_time INTEGER, parent_forward_id VARCHAR, user_nickname VARCHAR, user_card VARCHAR, reply_context_json VARCHAR, sender_user_id INTEGER, bot_user_id INTEGER, directly_mentions_bot BOOLEAN NOT NULL )""",
    """CREATE INDEX IF NOT EXISTS ix_message_group_id ON message (group_id)""",
    """CREATE INDEX IF NOT EXISTS ix_message_user_id ON message (user_id)""",
    """CREATE UNIQUE INDEX IF NOT EXISTS ux_message_platform_key ON message (platform_key)""",
    """CREATE TABLE IF NOT EXISTS messageattachment ( id INTEGER NOT NULL, msg_time INTEGER NOT NULL, message_id INTEGER, msg_id INTEGER, user_id INTEGER NOT NULL, group_id INTEGER, workspace_key VARCHAR NOT NULL, kind VARCHAR NOT NULL, source_type VARCHAR NOT NULL, file_name VARCHAR NOT NULL, mime_type VARCHAR, file_size INTEGER, sha256 VARCHAR, physical_path VARCHAR NOT NULL, virtual_path VARCHAR NOT NULL, created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL, metadata_json VARCHAR NOT NULL, PRIMARY KEY (id), CONSTRAINT uq_messageattachment_path_msg_time UNIQUE (physical_path, msg_time) )""",
    """CREATE INDEX IF NOT EXISTS ix_messageattachment_group_id ON messageattachment (group_id)""",
    """CREATE INDEX IF NOT EXISTS ix_messageattachment_kind ON messageattachment (kind)""",
    """CREATE INDEX IF NOT EXISTS ix_messageattachment_message_id ON messageattachment (message_id)""",
    """CREATE INDEX IF NOT EXISTS ix_messageattachment_msg_id ON messageattachment (msg_id)""",
    """CREATE INDEX IF NOT EXISTS ix_messageattachment_msg_time ON messageattachment (msg_time)""",
    """CREATE INDEX IF NOT EXISTS ix_messageattachment_user_id ON messageattachment (user_id)""",
    """CREATE INDEX IF NOT EXISTS ix_messageattachment_workspace_key ON messageattachment (workspace_key)""",
    """CREATE TABLE IF NOT EXISTS qq_group_membership ( bot_id INTEGER NOT NULL, group_id INTEGER NOT NULL, user_id INTEGER NOT NULL, active BOOLEAN NOT NULL, event_time INTEGER NOT NULL, message_floor INTEGER NOT NULL, PRIMARY KEY (bot_id, group_id, user_id) )""",
    """CREATE TABLE IF NOT EXISTS qq_message_recalls ( platform_key VARCHAR NOT NULL, PRIMARY KEY (platform_key) )""",
    """CREATE TABLE IF NOT EXISTS qq_session_ingress ( platform_key VARCHAR NOT NULL, cancelled BOOLEAN NOT NULL, PRIMARY KEY (platform_key) )""",
    """CREATE TABLE IF NOT EXISTS qq_sessions ( id INTEGER NOT NULL, bot_id INTEGER NOT NULL, group_scope_id INTEGER NOT NULL, user_id INTEGER NOT NULL, PRIMARY KEY (id), CHECK (group_scope_id >= 0) )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS ux_qq_session_scope ON qq_sessions (bot_id, group_scope_id, user_id)""",
    """CREATE TABLE IF NOT EXISTS scheduledtaskaccount ( job_id VARCHAR NOT NULL, bot_user_id VARCHAR NOT NULL, PRIMARY KEY (job_id) )""",
    """CREATE TABLE IF NOT EXISTS scheduledtaskmetadata ( id INTEGER NOT NULL, job_id VARCHAR NOT NULL, owner_user_id VARCHAR NOT NULL, target_type VARCHAR NOT NULL, target_id VARCHAR NOT NULL, prompt VARCHAR NOT NULL, archived BOOLEAN NOT NULL, archived_at INTEGER, created_from VARCHAR NOT NULL, delivery_mode VARCHAR NOT NULL, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, PRIMARY KEY (id) )""",
    """CREATE INDEX IF NOT EXISTS ix_scheduledtaskmetadata_archived ON scheduledtaskmetadata (archived)""",
    """CREATE INDEX IF NOT EXISTS ix_scheduledtaskmetadata_archived_at ON scheduledtaskmetadata (archived_at)""",
    """CREATE INDEX IF NOT EXISTS ix_scheduledtaskmetadata_created_from ON scheduledtaskmetadata (created_from)""",
    """CREATE INDEX IF NOT EXISTS ix_scheduledtaskmetadata_owner_user_id ON scheduledtaskmetadata (owner_user_id)""",
    """CREATE INDEX IF NOT EXISTS ix_scheduledtaskmetadata_target_id ON scheduledtaskmetadata (target_id)""",
    """CREATE INDEX IF NOT EXISTS ix_scheduledtaskmetadata_target_type ON scheduledtaskmetadata (target_type)""",
    """CREATE UNIQUE INDEX IF NOT EXISTS ix_scheduledtaskmetadata_job_id ON scheduledtaskmetadata (job_id)""",
    """CREATE TABLE IF NOT EXISTS taskconfig ( id INTEGER NOT NULL, job_id VARCHAR NOT NULL, name VARCHAR NOT NULL, description VARCHAR, handler_module VARCHAR NOT NULL, handler_function VARCHAR NOT NULL, trigger_type VARCHAR NOT NULL, trigger_args VARCHAR NOT NULL, enabled BOOLEAN NOT NULL, misfire_grace_time INTEGER NOT NULL, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, last_run_time INTEGER, next_run_time INTEGER, total_runs INTEGER NOT NULL, success_runs INTEGER NOT NULL, failed_runs INTEGER NOT NULL, PRIMARY KEY (id) )""",
    """CREATE INDEX IF NOT EXISTS ix_taskconfig_enabled ON taskconfig (enabled)""",
    """CREATE INDEX IF NOT EXISTS ix_taskconfig_name ON taskconfig (name)""",
    """CREATE UNIQUE INDEX IF NOT EXISTS ix_taskconfig_job_id ON taskconfig (job_id)""",
    """CREATE TABLE IF NOT EXISTS taskexecutionclaim ( job_id VARCHAR NOT NULL, token VARCHAR NOT NULL, expires_at FLOAT NOT NULL, sending BOOLEAN NOT NULL, PRIMARY KEY (job_id) )""",
    """CREATE TABLE IF NOT EXISTS taskexecutionhistory ( id INTEGER NOT NULL, job_id VARCHAR NOT NULL, execution_time INTEGER NOT NULL, status VARCHAR NOT NULL, duration_ms INTEGER, error_message VARCHAR, error_traceback VARCHAR, output_summary VARCHAR, groups_sent VARCHAR, messages_sent INTEGER NOT NULL, scheduled_time INTEGER, PRIMARY KEY (id) )""",
    """CREATE INDEX IF NOT EXISTS ix_taskexecutionhistory_execution_time ON taskexecutionhistory (execution_time)""",
    """CREATE INDEX IF NOT EXISTS ix_taskexecutionhistory_job_id ON taskexecutionhistory (job_id)""",
    """CREATE TABLE IF NOT EXISTS taskgroupmapping ( id INTEGER NOT NULL, job_id VARCHAR NOT NULL, group_id INTEGER NOT NULL, enabled BOOLEAN NOT NULL, created_at INTEGER NOT NULL, PRIMARY KEY (id) )""",
    """CREATE INDEX IF NOT EXISTS ix_taskgroupmapping_group_id ON taskgroupmapping (group_id)""",
    """CREATE INDEX IF NOT EXISTS ix_taskgroupmapping_job_id ON taskgroupmapping (job_id)""",
    """CREATE TABLE IF NOT EXISTS timestamp ( name VARCHAR NOT NULL, id VARCHAR, PRIMARY KEY (name) )""",
    """CREATE INDEX IF NOT EXISTS ix_timestamp_name ON timestamp (name)""",
    """CREATE TABLE IF NOT EXISTS user ( id INTEGER NOT NULL, name VARCHAR NOT NULL, model VARCHAR NOT NULL, PRIMARY KEY (id) )""",
    """CREATE TABLE IF NOT EXISTS qq_session_turns ( trigger_message_id INTEGER NOT NULL, session_id INTEGER NOT NULL, previous_trigger_id INTEGER, status VARCHAR NOT NULL, queued_at_ms INTEGER NOT NULL, input_json VARCHAR, reply_message_id INTEGER, delivered_at_ms INTEGER, delivery_status VARCHAR, PRIMARY KEY (trigger_message_id), CHECK (status IN ('queued','running','sending','settled','silent','failed','unknown')), FOREIGN KEY(trigger_message_id) REFERENCES message (id) ON DELETE CASCADE, FOREIGN KEY(session_id) REFERENCES qq_sessions (id) ON DELETE CASCADE, FOREIGN KEY(previous_trigger_id) REFERENCES qq_session_turns (trigger_message_id) ON DELETE SET NULL, UNIQUE (reply_message_id), FOREIGN KEY(reply_message_id) REFERENCES message (id) ON DELETE SET NULL )""",
    """CREATE INDEX IF NOT EXISTS ix_qq_session_turns ON qq_session_turns (session_id, trigger_message_id)""",
    """CREATE TABLE IF NOT EXISTS qq_group_exchanges ( trigger_id INTEGER NOT NULL, bot_id INTEGER NOT NULL, group_id INTEGER NOT NULL, reply_id INTEGER, delivered_at_ms INTEGER, PRIMARY KEY (trigger_id), FOREIGN KEY(trigger_id) REFERENCES qq_session_turns (trigger_message_id) ON DELETE CASCADE, FOREIGN KEY(reply_id) REFERENCES message (id) ON DELETE SET NULL )""",
    """CREATE INDEX IF NOT EXISTS ix_qq_group_recent ON qq_group_exchanges (bot_id, group_id, delivered_at_ms, trigger_id)""",
    """CREATE TABLE IF NOT EXISTS qq_group_reply_refs ( platform_key VARCHAR NOT NULL, trigger_id INTEGER NOT NULL, PRIMARY KEY (platform_key), FOREIGN KEY(trigger_id) REFERENCES qq_group_exchanges (trigger_id) ON DELETE CASCADE )""",
    """CREATE INDEX IF NOT EXISTS ix_qq_group_reply_refs_trigger_id ON qq_group_reply_refs (trigger_id)""",
    """CREATE TABLE IF NOT EXISTS platform_event_actions ( event_key VARCHAR NOT NULL, action VARCHAR NOT NULL, status VARCHAR NOT NULL, updated FLOAT NOT NULL, PRIMARY KEY (event_key) )""",
    """CREATE TABLE IF NOT EXISTS platform_event_inbox ( "key" VARCHAR NOT NULL, bot_id VARCHAR NOT NULL, payload TEXT NOT NULL, status VARCHAR NOT NULL, expires FLOAT NOT NULL, lease FLOAT NOT NULL, updated FLOAT NOT NULL, detail TEXT NOT NULL, proposal VARCHAR NOT NULL, policy TEXT NOT NULL, checked FLOAT NOT NULL, PRIMARY KEY ("key") )""",
    """CREATE INDEX IF NOT EXISTS ix_platform_event_ready ON platform_event_inbox (status, bot_id, updated)""",
)
