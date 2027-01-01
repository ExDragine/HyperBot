"""Named key/value event store shared by clockwork and wolfx."""

from sqlalchemy.orm import Session

from core.infrastructure.database.migrate import upgrade_database

from .engine import get_engine, run_repository
from .models import TimeStamp


class EventDatabase:
    def __init__(self):
        self.engine = get_engine()
        upgrade_database(self.engine)

    async def insert(self, name, id: str | None = None):
        def _do(bind):
            with Session(bind) as session:
                target = TimeStamp(name=name, id=id)
                session.add(target)
                session.commit()

        await run_repository(self.engine, _do)

    async def delete(self, name):
        def _do(bind):
            with Session(bind) as session:
                target = session.get(TimeStamp, name)
                if target:
                    session.delete(target)
                    session.commit()

        await run_repository(self.engine, _do)

    async def update(self, name, id):
        def _do(bind):
            with Session(bind) as session:
                target = session.get(TimeStamp, name)
                if target:
                    target.id = id
                    session.add(target)
                    session.commit()

        await run_repository(self.engine, _do)

    async def select(self, name):
        def _do(bind):
            with Session(bind) as session:
                target = session.get(TimeStamp, name)
                if target:
                    return target.id
                return None

        return await run_repository(self.engine, _do)
