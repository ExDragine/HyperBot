"""Durable report and per-target delivery state."""

import json
import time
import uuid
from pathlib import Path

from sqlalchemy import URL, create_engine

from core.application.news.schemas import Edition
from core.infrastructure.async_sqlite import run_transaction


class NewsRepository:
    def __init__(self, path="news.db"):
        self.path = str(path)
        self.engine = create_engine(URL.create("sqlite", database=str(Path(path).absolute())))

    async def _run(self, operation, *, read_only: bool = False):
        def work(database):
            if not read_only:
                database.exec_driver_sql("BEGIN IMMEDIATE")
            return operation(database)

        return await run_transaction(self.engine, work)

    async def initialize(self):
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)

        def create(database):
            database.exec_driver_sql(
                """CREATE TABLE IF NOT EXISTS news_reports(
                id TEXT PRIMARY KEY, board TEXT, namespace TEXT, scheduled_at REAL,
                status TEXT, stage TEXT, evidence TEXT, payload TEXT, image BLOB,
                error TEXT, lease TEXT, lease_until REAL DEFAULT 0, updated_at REAL)"""
            )
            database.exec_driver_sql(
                """CREATE TABLE IF NOT EXISTS news_deliveries(
                report_id TEXT, target TEXT, state TEXT DEFAULT 'pending',
                attempts INTEGER DEFAULT 0, lease TEXT, lease_until REAL DEFAULT 0,
                error TEXT, updated_at REAL, PRIMARY KEY(report_id,target))"""
            )

        await self._run(create)

    @staticmethod
    def _decode(row):
        if not row:
            return None
        result = dict(row)
        for key in ("evidence", "payload"):
            result[key] = json.loads(result[key]) if result[key] else None
        return result

    async def get(self, report_id):
        return await self._run(
            lambda database: self._decode(
                database.exec_driver_sql(
                    "SELECT * FROM news_reports WHERE id=?", (report_id,)
                ).mappings().fetchone()
            ), read_only=True,
        )

    async def latest(self, board):
        query = (
            "SELECT * FROM news_reports WHERE board=? AND namespace='published' "
            "AND status IN ('ready','degraded') ORDER BY scheduled_at DESC LIMIT 1"
        )
        return await self._run(
            lambda database: self._decode(database.exec_driver_sql(query, (board,)).mappings().fetchone()), read_only=True,
        )

    async def claim(self, edition: Edition, ttl=330):
        now = time.time()
        token = uuid.uuid4().hex

        def claim_report(database):
            database.exec_driver_sql(
                "INSERT OR IGNORE INTO news_reports VALUES"
                "(?,?,?,?,?,'collect','[]',NULL,NULL,NULL,NULL,0,?)",
                (
                    edition.report_id,
                    edition.board,
                    edition.namespace,
                    edition.scheduled_at.timestamp(),
                    "pending",
                    now,
                ),
            )
            changed = database.exec_driver_sql(
                "UPDATE news_reports SET status='generating',lease=?,lease_until=?,updated_at=? "
                "WHERE id=? AND status NOT IN ('ready','degraded') AND lease_until<=?",
                (token, now + ttl, now, edition.report_id, now),
            ).rowcount
            return token if changed else None

        return await self._run(claim_report)

    async def complete(self, report_id, token, status, articles, payload):
        """Persist a finished report; fails if the generation lease was lost."""
        now = time.time()
        evidence = json.dumps(
            [article.model_dump(mode="json") for article in articles],
            ensure_ascii=False,
        )
        data = json.dumps(payload.model_dump(mode="json"), ensure_ascii=False)

        def save(database):
            changed = database.exec_driver_sql(
                "UPDATE news_reports SET stage='complete',status=?,evidence=?,payload=?,"
                "lease=NULL,lease_until=0,updated_at=?,error=NULL "
                "WHERE id=? AND lease=? AND lease_until>?",
                (status, evidence, data, now, report_id, token, now),
            ).rowcount
            if not changed:
                raise RuntimeError("news lease lost")

        await self._run(save)

    async def fail(self, report_id, token, error):
        now = time.time()
        await self._run(
            lambda database: database.exec_driver_sql(
                "UPDATE news_reports SET status='failed',error=?,lease=NULL,"
                "lease_until=0,updated_at=? WHERE id=? AND lease=?",
                (error[:200], now, report_id, token),
            ).rowcount
        )

    async def set_image(self, report_id, image):
        await self._run(
            lambda database: database.exec_driver_sql(
                "UPDATE news_reports SET image=?,updated_at=? WHERE id=?",
                (image, time.time(), report_id),
            ).rowcount
        )

    async def stage_deliveries(self, report_id, targets):
        now = time.time()

        def stage(database):
            for target in sorted(set(targets)):
                database.exec_driver_sql(
                    "INSERT OR IGNORE INTO news_deliveries"
                    "(report_id,target,updated_at) VALUES(?,?,?)",
                    (report_id, target, now),
                )

        await self._run(stage)

    async def claim_delivery(self, report_id, target, ttl):
        """Only one worker may leave pending. Expired sends need reconciliation."""
        token = uuid.uuid4().hex

        def claim(database):
            now = time.time()
            changed = database.exec_driver_sql(
                "UPDATE news_deliveries SET state='sending',lease=?,lease_until=?,updated_at=?,"
                "error=NULL,attempts=attempts+1 WHERE report_id=? AND target=? AND state='pending'",
                (token, now + ttl, now, report_id, target),
            ).rowcount
            return token if changed else None

        return await self._run(claim)

    async def deliveries(self, report_id):
        def read(database):
            now = time.time()
            database.exec_driver_sql(
                "UPDATE news_deliveries SET state='unknown',error='LeaseExpired',lease=NULL,lease_until=0,updated_at=? "
                "WHERE report_id=? AND state='sending' AND lease_until<=?",
                (now, report_id, now),
            )
            return [
                dict(row)
                for row in database.exec_driver_sql(
                    "SELECT * FROM news_deliveries WHERE report_id=? ORDER BY target", (report_id,)
                ).mappings()
            ]

        return await self._run(read)

    async def mark_delivery(self, report_id, target, state, error=None, *, token):
        if state not in {"sent", "failed", "unknown"}:
            raise ValueError("invalid delivery result")
        changed = await self._run(
            lambda database: database.exec_driver_sql(
                "UPDATE news_deliveries SET state=?,error=?,lease=NULL,lease_until=0,updated_at=? "
                "WHERE report_id=? AND target=? AND state='sending' AND lease=?",
                (state, error, time.time(), report_id, target, token),
            ).rowcount
        )
        if not changed:
            raise RuntimeError("news delivery lease lost")

    async def retry_failed(self, report_id, targets):
        now = time.time()

        def requeue(database):
            requeued = []
            for target in targets:
                changed = database.exec_driver_sql(
                    "UPDATE news_deliveries SET state='pending',updated_at=? "
                    "WHERE report_id=? AND target=? AND state='failed'",
                    (now, report_id, target),
                ).rowcount
                if changed:
                    requeued.append(target)
            return requeued

        return await self._run(requeue)

    async def prune(self, retention_days):
        now = time.time()
        cutoff = now - retention_days * 86400

        def remove(database):
            rows = database.exec_driver_sql(
                "SELECT id FROM news_reports WHERE updated_at<? AND lease_until<=? "
                "AND NOT EXISTS (SELECT 1 FROM news_deliveries WHERE report_id=news_reports.id "
                "AND (updated_at>=? OR state='pending' OR (state='sending' AND lease_until>?)))",
                (cutoff, now, cutoff, now),
            ).mappings().fetchall()
            for row in rows:
                database.exec_driver_sql("DELETE FROM news_deliveries WHERE report_id=?", (row["id"],))
                database.exec_driver_sql("DELETE FROM news_reports WHERE id=?", (row["id"],))
            return len(rows)

        return await self._run(remove)
