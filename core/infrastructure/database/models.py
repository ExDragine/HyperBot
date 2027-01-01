"""SQLAlchemy tables and the plain result types returned by the store.

Models keep their historical definition order so generated table metadata and
column order stay identical to the previous single-module implementation.
"""

from dataclasses import dataclass

from sqlalchemy import Column, Index, String, Table, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from core.infrastructure.database.base import Base

MESSAGE_SOURCE_TYPE_NORMAL = "message"
MESSAGE_SOURCE_TYPE_FORWARD_NODE = "forward_node"


class User(Base, kw_only=True):
    __tablename__ = "user"
    id: Mapped[int | None] = mapped_column(default=None, primary_key=True, nullable=False)
    name: Mapped[str] = mapped_column()
    model: Mapped[str] = mapped_column()


class Message(Base, kw_only=True):
    __tablename__ = "message"
    __table_args__ = (
        Index("ux_message_platform_key", "platform_key", unique=True),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int | None] = mapped_column(default=None, primary_key=True, nullable=False)
    time: Mapped[int] = mapped_column()
    platform_key: Mapped[str | None] = mapped_column(default=None)
    parent_message_id: Mapped[int | None] = mapped_column(default=None)
    msg_id: Mapped[int | None] = mapped_column(default=None)
    user_id: Mapped[int] = mapped_column(index=True)
    group_id: Mapped[int | None] = mapped_column(default=None, index=True)
    user_name: Mapped[str | None] = mapped_column(default=None)
    role: Mapped[str] = mapped_column()
    content: Mapped[str] = mapped_column()
    model_content: Mapped[str | None] = mapped_column(default=None)
    raw_segments_json: Mapped[str | None] = mapped_column(default=None)
    normalized_version: Mapped[int] = mapped_column(default=0)
    normalized_status: Mapped[str] = mapped_column(default="legacy")
    source_type: Mapped[str] = mapped_column(default=MESSAGE_SOURCE_TYPE_NORMAL)
    parent_msg_id: Mapped[int | None] = mapped_column(default=None)
    parent_msg_time: Mapped[int | None] = mapped_column(default=None)
    parent_forward_id: Mapped[str | None] = mapped_column(default=None)
    user_nickname: Mapped[str | None] = mapped_column(default=None)
    user_card: Mapped[str | None] = mapped_column(default=None)
    reply_context_json: Mapped[str | None] = mapped_column(default=None)
    sender_user_id: Mapped[int | None] = mapped_column(default=None)
    bot_user_id: Mapped[int | None] = mapped_column(default=None)
    directly_mentions_bot: Mapped[bool] = mapped_column(default=False)

    @property
    def persisted_id(self) -> int:
        if self.id is None:
            raise ValueError("Message has no database ID")
        return self.id


@dataclass(frozen=True, slots=True)
class MessageSearchResult:
    """A message hit with optional FTS ranking metadata."""

    message: Message
    score: float | None = None
    snippet: str | None = None


class TimeStamp(Base, kw_only=True):
    __tablename__ = "timestamp"
    name: Mapped[str] = mapped_column(primary_key=True, index=True)
    id: Mapped[str | None] = mapped_column(default=None)


class MessageAttachment(Base, kw_only=True):
    __tablename__ = "messageattachment"
    __table_args__ = (
        UniqueConstraint("physical_path", "msg_time", name="uq_messageattachment_path_msg_time"),
    )

    id: Mapped[int | None] = mapped_column(default=None, primary_key=True, nullable=False)
    msg_time: Mapped[int] = mapped_column(index=True)
    message_id: Mapped[int | None] = mapped_column(default=None, index=True)
    msg_id: Mapped[int | None] = mapped_column(default=None, index=True)
    user_id: Mapped[int] = mapped_column(index=True)
    group_id: Mapped[int | None] = mapped_column(default=None, index=True)
    workspace_key: Mapped[str] = mapped_column(index=True)
    kind: Mapped[str] = mapped_column(index=True)
    source_type: Mapped[str] = mapped_column(default="message")
    file_name: Mapped[str] = mapped_column()
    mime_type: Mapped[str | None] = mapped_column(default=None)
    file_size: Mapped[int | None] = mapped_column(default=None)
    sha256: Mapped[str | None] = mapped_column(default=None)
    physical_path: Mapped[str] = mapped_column()
    virtual_path: Mapped[str] = mapped_column()
    created_at: Mapped[int] = mapped_column()
    expires_at: Mapped[int] = mapped_column()
    metadata_json: Mapped[str] = mapped_column(default="{}")


class GroupSettings(Base, kw_only=True):
    __tablename__ = "group_settings"
    id: Mapped[int | None] = mapped_column(default=None, primary_key=True, nullable=False)
    group_id: Mapped[int] = mapped_column(index=True)
    key: Mapped[str] = mapped_column(index=True)
    value: Mapped[str] = mapped_column()
    updated_at: Mapped[int] = mapped_column()

attachment_gc = Table("attachment_gc", Base.metadata, Column("physical_path", String, primary_key=True))
