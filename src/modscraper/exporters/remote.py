"""Exporters that talk to other systems: PostgreSQL and webhooks."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator

from ..netguard import UnsafeURL, check_public_url
from ..records import Record
from ..registry import exporters
from .base import Exporter, RunContext, UnsafeOutput

log = logging.getLogger(__name__)

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")


class PostgresOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    #: target table, created if missing
    table: str = "scraped_records"
    #: connection string; default: the service database (DATABASE_URL)
    dsn: str | None = None
    kinds: list[str] = []

    @field_validator("table")
    @classmethod
    def _ident(cls, v: str) -> str:
        if not _IDENT.match(v):
            raise ValueError("table must be a plain SQL identifier (letters, digits, _)")
        return v


@exporters.register
class Postgres(Exporter):
    name = "postgres"
    Options = PostgresOptions
    shorthand_field = "table"
    description = "PostgreSQL-Tabelle (job_id, kind, url, data jsonb, scraped_at)"

    @classmethod
    def check(cls, options: BaseModel, ctx: RunContext) -> None:
        if options.dsn and not ctx.trusted and not ctx.allow_custom_dsn:  # type: ignore[attr-defined]
            raise UnsafeOutput("custom dsn is disabled for API jobs (set ALLOW_CUSTOM_DSN=true)")
        if not (options.dsn or ctx.database_url):  # type: ignore[attr-defined]
            raise UnsafeOutput("postgres output needs 'dsn' or DATABASE_URL")

    async def open(self) -> None:
        import psycopg  # imported lazily: only needed when used

        o = self.options
        self.count = 0
        self._conn = await psycopg.AsyncConnection.connect(o.dsn or self.ctx.database_url, autocommit=True)  # type: ignore[attr-defined]
        async with self._conn.cursor() as cur:
            await cur.execute(
                f'CREATE TABLE IF NOT EXISTS "{o.table}" ('  # type: ignore[attr-defined]
                "id bigserial PRIMARY KEY, job_id text, kind text NOT NULL, url text NOT NULL, "
                "data jsonb NOT NULL, scraped_at timestamptz NOT NULL DEFAULT now())"
            )

    async def write(self, records: list[Record]) -> None:
        from psycopg.types.json import Jsonb

        kinds = set(self.options.kinds)  # type: ignore[attr-defined]
        rows = [(r.job_id, r.kind, r.url, Jsonb(r.data), r.scraped_at) for r in records if not kinds or r.kind in kinds]
        if not rows:
            return
        async with self._conn.cursor() as cur:
            await cur.executemany(
                f'INSERT INTO "{self.options.table}" (job_id, kind, url, data, scraped_at) '  # type: ignore[attr-defined]
                "VALUES (%s, %s, %s, %s, %s)",
                rows,
            )
        self.count += len(rows)

    async def close(self, failed: bool = False) -> None:
        if getattr(self, "_conn", None):
            await self._conn.close()

    def describe(self) -> dict[str, Any]:
        return {"type": self.name, "table": self.options.table, "records": getattr(self, "count", 0)}  # type: ignore[attr-defined]


class WebhookOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: HttpUrl
    headers: dict[str, str] = {}
    batch_size: int = Field(100, ge=1, le=5000)
    #: send {"event": "finished"} when the job ends
    notify_finish: bool = True
    timeout_s: float = Field(15, gt=0, le=120)
    retries: int = Field(3, ge=0, le=10)
    kinds: list[str] = []


@exporters.register
class Webhook(Exporter):
    name = "webhook"
    Options = WebhookOptions
    shorthand_field = "url"
    description = "POST der Datensätze als JSON an eine URL (in Batches)"

    @classmethod
    def check(cls, options: BaseModel, ctx: RunContext) -> None:
        if not ctx.trusted and ctx.block_private_networks:
            try:
                check_public_url(str(options.url))  # type: ignore[attr-defined]
            except UnsafeURL as e:
                raise UnsafeOutput(f"webhook: {e}") from None

    async def open(self) -> None:
        import httpx

        o = self.options
        self.count = 0
        self._buf: list[dict[str, Any]] = []
        self._client = httpx.AsyncClient(timeout=o.timeout_s, headers=o.headers, follow_redirects=False)  # type: ignore[attr-defined]

    async def _post(self, payload: dict[str, Any]) -> None:
        import httpx

        o = self.options
        delay = 1.0
        err: Exception = RuntimeError("webhook not called")
        for attempt in range(o.retries + 1):  # type: ignore[attr-defined]
            try:
                resp = await self._client.post(str(o.url), content=json.dumps(payload, default=str),  # type: ignore[attr-defined]
                                               headers={"content-type": "application/json"})
            except httpx.TransportError as e:  # network problem: retry
                err = e
            else:
                if resp.status_code >= 500 or resp.status_code == 429:
                    err = RuntimeError(f"webhook answered {resp.status_code}")
                else:
                    resp.raise_for_status()  # other 4xx: give up at once
                    return
            if attempt < o.retries:  # type: ignore[attr-defined]
                await asyncio.sleep(delay)
                delay *= 2
        raise err

    async def _flush(self) -> None:
        if self._buf:
            batch, self._buf = self._buf, []
            await self._post({"job_id": self.ctx.job_id, "tags": self.ctx.tags, "records": batch})

    async def write(self, records: list[Record]) -> None:
        kinds = set(self.options.kinds)  # type: ignore[attr-defined]
        for r in records:
            if not kinds or r.kind in kinds:
                self._buf.append(r.to_dict())
                self.count += 1
                if len(self._buf) >= self.options.batch_size:  # type: ignore[attr-defined]
                    await self._flush()

    async def close(self, failed: bool = False) -> None:
        if not getattr(self, "_client", None):
            return
        try:
            await self._flush()
            if self.options.notify_finish:  # type: ignore[attr-defined]
                await self._post({"job_id": self.ctx.job_id, "tags": self.ctx.tags, "event": "failed" if failed else "finished",
                                  "records_sent": self.count})
        finally:
            await self._client.aclose()

    def describe(self) -> dict[str, Any]:
        return {"type": self.name, "url": str(self.options.url), "records": getattr(self, "count", 0)}  # type: ignore[attr-defined]
