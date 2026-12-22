"""Shared QQ message store, initialized by the plugin startup hook."""

from utils.database import MessageDatabase

messages_db: MessageDatabase | None = None


def get_database() -> MessageDatabase:
    if messages_db is None:
        raise RuntimeError("QQ message storage has not started")
    return messages_db
