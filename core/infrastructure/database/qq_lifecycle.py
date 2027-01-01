"""Durable QQ group recall and membership boundaries."""

from sqlalchemy import Engine, ForeignKey, Integer, delete, exists, func, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Mapped, Session, aliased, mapped_column

from core.contracts.sessions import platform_message_key
from core.infrastructure.database.base import Base

from .engine import run_repository
from .models import Message, MessageAttachment


class QqRecall(Base, kw_only=True):
    __tablename__ = "qq_message_recalls"

    platform_key: Mapped[str] = mapped_column(primary_key=True)


class QqGroupReplyRef(Base, kw_only=True):
    __tablename__ = "qq_group_reply_refs"

    platform_key: Mapped[str] = mapped_column(primary_key=True)
    trigger_id: Mapped[int] = mapped_column(Integer, ForeignKey("qq_group_exchanges.trigger_id", ondelete="CASCADE"), index=True)


class QqIngress(Base, kw_only=True):
    __tablename__ = "qq_session_ingress"

    platform_key: Mapped[str] = mapped_column(primary_key=True)
    cancelled: Mapped[bool] = mapped_column(default=False)


class QqMembership(Base, kw_only=True):
    __tablename__ = "qq_group_membership"

    bot_id: Mapped[int] = mapped_column(primary_key=True)
    group_id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(primary_key=True)  # 0 represents the bot's access to the whole group.
    active: Mapped[bool] = mapped_column()
    event_time: Mapped[int] = mapped_column()
    message_floor: Mapped[int] = mapped_column()


def _contains_recalled_reply_part(platform_key):
    """The stored body may cover multiple QQ receipts."""
    owner = aliased(QqGroupReplyRef)
    part = aliased(QqGroupReplyRef)
    return exists().where(owner.platform_key == platform_key, part.trigger_id == owner.trigger_id,
                          QqRecall.platform_key == part.platform_key)


def visible_qq_message():
    return ~exists().where(QqRecall.platform_key == Message.platform_key) & ~_contains_recalled_reply_part(Message.platform_key)


def close_ingress(session: Session, platform_key: str | None) -> None:
    if platform_key is not None:
        session.execute(delete(QqIngress).where(QqIngress.platform_key == platform_key, ~QqIngress.cancelled))


def recall_key(bot_id: int, group_id: int, sequence: int | str) -> str:
    key = platform_message_key(msg_id=sequence, user_id=None, group_id=group_id, bot_user_id=bot_id)
    if key is None:
        raise ValueError("QQ recall requires a message sequence")
    return key


def recalled_sequences(session: Session, bot_id: int, group_id: int, sequences) -> set[str]:
    keys = {recall_key(bot_id, group_id, sequence) for sequence in sequences if sequence is not None}
    if not keys:
        return set()
    direct = select(QqRecall.platform_key).where(QqRecall.platform_key.in_(keys))
    multipart = select(QqGroupReplyRef.platform_key).where(
        QqGroupReplyRef.platform_key.in_(keys), _contains_recalled_reply_part(QqGroupReplyRef.platform_key),
    )
    found = session.scalars(direct.union_all(multipart))
    return {key.rsplit(":", 1)[-1] for key in found}


def cancelled_sequences(session: Session, bot_id: int, group_id: int | None, user_id: int, sequences) -> set[str]:
    keys = {platform_message_key(msg_id=sequence, user_id=user_id, group_id=group_id, bot_user_id=bot_id) for sequence in sequences}
    if not keys:
        return set()
    found = session.scalars(select(QqIngress.platform_key).where(QqIngress.platform_key.in_(keys), QqIngress.cancelled)).all()
    return {key.rsplit(":", 1)[-1] for key in found}


def group_boundaries(session: Session, bot_id: int, group_id: int, user_id: int):
    return session.scalars(select(QqMembership).where(
        QqMembership.bot_id == bot_id, QqMembership.group_id == group_id,
        QqMembership.user_id.in_((0, user_id)),
    )).all()


class QqLifecycleStore:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    async def recall(self, bot_id: int, group_id: int, sequence: int) -> None:
        def write(bind):
            with Session(bind) as session:
                session.execute(insert(QqRecall).values(
                    platform_key=recall_key(bot_id, group_id, sequence),
                ).on_conflict_do_nothing())
                session.commit()

        await run_repository(self.engine, write)

    async def recalled(self, bot_id: int, group_id: int, sequences) -> set[str]:
        def read(bind):
            with Session(bind) as session:
                return recalled_sequences(session, bot_id, group_id, sequences)

        return await run_repository(self.engine, read)

    async def recalled_attachment_paths(self, bot_id: int, group_id: int) -> list[str]:
        def read(bind):
            with Session(bind) as session:
                return list(session.scalars(
                    select(MessageAttachment.virtual_path).join(Message, MessageAttachment.message_id == Message.id)
                    .where(Message.bot_user_id == bot_id, Message.group_id == group_id, ~visible_qq_message())
                    .distinct(),
                ).all())

        return await run_repository(self.engine, read)

    async def finish_ingress(self, platform_key: str) -> None:
        def write(bind):
            with Session(bind) as session:
                close_ingress(session, platform_key)
                session.commit()

        await run_repository(self.engine, write)

    async def cancel_ingress(self, platform_key: str) -> None:
        def write(bind):
            with Session(bind) as session:
                session.execute(insert(QqIngress).values(platform_key=platform_key, cancelled=True).on_conflict_do_update(
                    index_elements=["platform_key"], set_={"cancelled": True},
                ))
                session.commit()

        await run_repository(self.engine, write)

    async def membership(self, bot_id: int, group_id: int, user_id: int, event_time: int, *, active: bool) -> bool:
        def write(bind):
            with Session(bind) as session:
                current = session.get(QqMembership, (bot_id, group_id, user_id))
                if current is not None and (current.event_time > event_time or (
                    current.event_time == event_time and current.active == active
                )):
                    return False
                floor = session.scalars(select(func.max(Message.id)).where(
                    Message.bot_user_id == bot_id, Message.group_id == group_id,
                )).one() or 0
                statement = insert(QqMembership).values(
                    bot_id=bot_id, group_id=group_id, user_id=user_id,
                    event_time=event_time, active=active, message_floor=floor,
                )
                updated = session.connection().execute(statement.on_conflict_do_update(
                    index_elements=["bot_id", "group_id", "user_id"],
                    set_={"event_time": event_time, "active": active, "message_floor": floor},
                    where=QqMembership.event_time <= event_time,
                ))
                session.commit()
                return updated.rowcount == 1

        return await run_repository(self.engine, write)

    async def permits_checkpoint(self, bot_id: int, group_id: int, user_id: int, trigger_id: int, sequences) -> bool:
        """A checkpoint cannot cross a membership boundary or revive a withdrawn source."""
        def read(bind):
            with Session(bind) as session:
                boundaries = group_boundaries(session, bot_id, group_id, user_id)
                return (
                    all(item.active and trigger_id > item.message_floor for item in boundaries)
                    and not recalled_sequences(session, bot_id, group_id, sequences)
                    and not cancelled_sequences(session, bot_id, group_id, user_id, sequences)
                )

        return await run_repository(self.engine, read)

    async def permits(self, bot_id: int, group_id: int, user_id: int, message_id: int, sequence: int) -> bool:
        def read(bind):
            with Session(bind) as session:
                boundaries = group_boundaries(session, bot_id, group_id, user_id)
                key = recall_key(bot_id, group_id, sequence)
                ingress = session.get(QqIngress, key)
                return all(item.active and message_id > item.message_floor for item in boundaries) and (
                    session.get(QqRecall, key) is None and not (ingress is not None and ingress.cancelled)
                )

        return await run_repository(self.engine, read)
