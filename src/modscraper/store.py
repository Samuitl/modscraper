"""PostgreSQL job store: queue, status and results in two tables.

The queue uses ``SELECT ... FOR UPDATE SKIP LOCKED`` so any number of workers
can poll the same table without handing out a job twice. Workers send a
heartbeat; a running job whose heartbeat is older than JOB_STALE_SECONDS
(worker crashed) is picked up again, at most JOB_MAX_ATTEMPTS times.
"""

from __future__ import annotations

import uuid
from typing import Any

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from .exporters.base import Exporter, RunContext
from .records import Record

SCHEMA = """
CREATE TABLE IF NOT EXISTS scraper_jobs (
    id              uuid PRIMARY KEY,
    status          text NOT NULL,
    spec            jsonb NOT NULL,
    priority        int NOT NULL DEFAULT 0,
    attempts        int NOT NULL DEFAULT 0,
    cancel_requested boolean NOT NULL DEFAULT false,
    worker_id       text,
    stats           jsonb,
    error           text,
    created_at      timestamptz NOT NULL DEFAULT now(),
    started_at      timestamptz,
    finished_at     timestamptz,
    heartbeat_at    timestamptz
);
CREATE INDEX IF NOT EXISTS scraper_jobs_queue_idx ON scraper_jobs (status, priority DESC, created_at);
CREATE TABLE IF NOT EXISTS scraper_results (
    id          bigserial PRIMARY KEY,
    job_id      uuid NOT NULL REFERENCES scraper_jobs(id) ON DELETE CASCADE,
    kind        text NOT NULL,
    url         text NOT NULL,
    data        jsonb NOT NULL,
    scraped_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS scraper_results_job_idx ON scraper_results (job_id, id);
CREATE INDEX IF NOT EXISTS scraper_results_kind_idx ON scraper_results (job_id, kind, id);
"""

#: terminal states
FINAL = ("done", "partial", "failed", "cancelled")

_JOB_COLS = (
    "id, status, spec, priority, attempts, cancel_requested, worker_id, stats, error, "
    "created_at, started_at, finished_at, heartbeat_at"
)


class JobStore:
    def __init__(self, pool: AsyncConnectionPool) -> None:
        self.pool = pool

    @classmethod
    async def connect(cls, dsn: str, min_size: int = 1, max_size: int = 10) -> "JobStore":
        pool = AsyncConnectionPool(dsn, min_size=min_size, max_size=max_size, open=False,
                                   kwargs={"autocommit": True})
        await pool.open(wait=True, timeout=60)
        store = cls(pool)
        await store.init_schema()
        return store

    async def close(self) -> None:
        await self.pool.close()

    async def init_schema(self) -> None:
        async with self.pool.connection() as conn:
            async with conn.transaction():
                # API and workers start at the same time: serialize the DDL
                await conn.execute("SELECT pg_advisory_xact_lock(727274)")
                await conn.execute(SCHEMA)

    # --- API side -----------------------------------------------------------------

    async def count_pending(self) -> int:
        async with self.pool.connection() as conn:
            cur = await conn.execute("SELECT count(*) FROM scraper_jobs WHERE status IN ('queued', 'running')")
            row = await cur.fetchone()
            return int(row[0]) if row else 0

    async def enqueue(self, spec: dict[str, Any], priority: int = 0) -> str:
        job_id = str(uuid.uuid4())
        async with self.pool.connection() as conn:
            await conn.execute(
                "INSERT INTO scraper_jobs (id, status, spec, priority) VALUES (%s, 'queued', %s, %s)",
                (job_id, Jsonb(spec), priority),
            )
        return job_id

    async def get(self, job_id: str) -> dict[str, Any] | None:
        async with self.pool.connection() as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(f"SELECT {_JOB_COLS}, "
                              "(SELECT count(*) FROM scraper_results r WHERE r.job_id = j.id) AS result_count "
                              "FROM scraper_jobs j WHERE id = %s", (job_id,))
            return await cur.fetchone()

    async def list(self, status: str | None, limit: int, offset: int) -> list[dict[str, Any]]:
        where, args = ("WHERE status = %s", [status]) if status else ("", [])
        async with self.pool.connection() as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(
                f"SELECT id, status, priority, attempts, stats, error, created_at, started_at, finished_at "
                f"FROM scraper_jobs {where} ORDER BY created_at DESC LIMIT %s OFFSET %s",
                (*args, limit, offset),
            )
            return await cur.fetchall()

    async def results(self, job_id: str, kind: str | None, after_id: int, limit: int) -> list[dict[str, Any]]:
        q = "SELECT id, kind, url, data, scraped_at FROM scraper_results WHERE job_id = %s AND id > %s"
        args: list[Any] = [job_id, after_id]
        if kind:
            q += " AND kind = %s"
            args.append(kind)
        q += " ORDER BY id LIMIT %s"
        args.append(limit)
        async with self.pool.connection() as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(q, args)
            return await cur.fetchall()

    async def cancel(self, job_id: str) -> str | None:
        """Queued jobs are cancelled at once, running ones are flagged for the worker."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE scraper_jobs SET "
                "status = CASE WHEN status = 'queued' THEN 'cancelled' ELSE status END, "
                "finished_at = CASE WHEN status = 'queued' THEN now() ELSE finished_at END, "
                "cancel_requested = (status = 'running') "
                "WHERE id = %s AND status IN ('queued', 'running') RETURNING status",
                (job_id,),
            )
            row = await cur.fetchone()
            return row[0] if row else None

    async def delete(self, job_id: str) -> bool:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "DELETE FROM scraper_jobs WHERE id = %s AND status = ANY(%s)", (job_id, list(FINAL))
            )
            return cur.rowcount > 0

    # --- worker side ----------------------------------------------------------------

    async def claim(self, worker_id: str, stale_seconds: int) -> dict[str, Any] | None:
        async with self.pool.connection() as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(
                """
                UPDATE scraper_jobs SET status = 'running', worker_id = %s, started_at = now(),
                       heartbeat_at = now(), attempts = attempts + 1
                WHERE id = (
                    SELECT id FROM scraper_jobs
                    WHERE status = 'queued'
                       OR (status = 'running' AND heartbeat_at < now() - make_interval(secs => %s))
                    ORDER BY priority DESC, created_at
                    FOR UPDATE SKIP LOCKED
                    LIMIT 1)
                RETURNING id, spec, attempts, cancel_requested
                """,
                (worker_id, stale_seconds),
            )
            return await cur.fetchone()

    async def heartbeat(self, job_id: str, worker_id: str) -> bool:
        """Returns True if the job should be cancelled."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE scraper_jobs SET heartbeat_at = now() WHERE id = %s AND worker_id = %s "
                "RETURNING cancel_requested",
                (job_id, worker_id),
            )
            row = await cur.fetchone()
            return bool(row and row[0])

    async def clear_results(self, job_id: str) -> None:
        async with self.pool.connection() as conn:
            await conn.execute("DELETE FROM scraper_results WHERE job_id = %s", (job_id,))

    async def finish(self, job_id: str, status: str, stats: dict[str, Any] | None, error: str | None = None) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE scraper_jobs SET status = %s, stats = %s, error = %s, finished_at = now() WHERE id = %s",
                (status, Jsonb(stats) if stats is not None else None, error, job_id),
            )

    async def requeue(self, job_id: str) -> None:
        """Hand a job back (worker shutting down)."""
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE scraper_jobs SET status = 'queued', worker_id = NULL, attempts = greatest(attempts - 1, 0) "
                "WHERE id = %s AND status = 'running'",
                (job_id,),
            )

    async def save_results(self, records: list[Record]) -> None:
        if not records:
            return
        async with self.pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.executemany(
                    "INSERT INTO scraper_results (job_id, kind, url, data, scraped_at) VALUES (%s, %s, %s, %s, %s)",
                    [(r.job_id, r.kind, r.url, Jsonb(r.data), r.scraped_at) for r in records],
                )


class ResultSink(Exporter):
    """Internal exporter: stores every record for ``GET /jobs/{id}/results``."""

    name = "store"

    def __init__(self, store: JobStore, ctx: RunContext) -> None:
        super().__init__(options=None, ctx=ctx)  # type: ignore[arg-type]
        self.store = store
        self.count = 0

    async def write(self, records: list[Record]) -> None:
        await self.store.save_results(records)
        self.count += len(records)

    def describe(self) -> dict[str, Any]:
        return {"type": "store", "records": self.count}
