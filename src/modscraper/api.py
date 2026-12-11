"""REST API: other programs submit jobs here and fetch the results.

    POST   /jobs                 submit a job (body = job spec, optional "priority")
    GET    /jobs                 list jobs (?status=queued|running|done|partial|failed|cancelled)
    GET    /jobs/{id}            status, stats, error
    GET    /jobs/{id}/results    results, paged (?kind=emails&after_id=0&limit=500)
    GET    /jobs/{id}/export     all results as a file (?format=csv|jsonl|json&kind=emails)
    POST   /jobs/{id}/cancel     cancel a queued or running job
    DELETE /jobs/{id}            delete a finished job and its results
    GET    /plugins              available extractors/exporters with their options
    GET    /health

Interactive docs: /docs
"""

from __future__ import annotations

import hmac
import logging
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, Security, status
from fastapi.security import APIKeyHeader
from pydantic import Field

from . import __version__
from .config import Settings
from .exporters.base import RunContext
from .registry import exporters, extractors, load_plugins
from .runner import preflight
from .schema import JobSpec
from .export import render_export
from .store import JobStore

log = logging.getLogger("modscraper.api")

JobStatus = Literal["queued", "running", "done", "partial", "failed", "cancelled"]


class JobRequest(JobSpec):
    priority: int = Field(0, ge=-100, le=100, description="higher runs first")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings: Settings = app.state.settings
    load_plugins()
    if not settings.api_key:
        log.warning("API_KEY is not set: the API accepts requests without authentication")
    app.state.store = await JobStore.connect(settings.require_db(), min_size=1, max_size=10)
    try:
        yield
    finally:
        await app.state.store.close()


def create_app(settings: Settings | None = None) -> FastAPI:
    app = FastAPI(title="modscraper", version=__version__, lifespan=lifespan)
    app.state.settings = settings or Settings.from_env()
    key_header = APIKeyHeader(name="X-API-Key", auto_error=False)

    def auth(request: Request, key: str | None = Security(key_header)) -> None:
        expected = request.app.state.settings.api_key
        if expected and not (key and hmac.compare_digest(key, expected)):
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "missing or wrong X-API-Key")

    def store(request: Request) -> JobStore:
        return request.app.state.store

    @app.get("/health")
    async def health(s: JobStore = Depends(store)) -> dict[str, Any]:
        await s.count_pending()
        return {"status": "ok", "version": __version__}

    @app.get("/plugins", dependencies=[Depends(auth)])
    async def plugins() -> dict[str, Any]:
        return {
            "extractors": {
                n: {"description": c.description, "in_all": c.in_all, "options": c.Options.model_json_schema()}
                for n, c in extractors.items()
            },
            "exporters": {
                n: {"description": c.description, "shorthand": c.shorthand_field, "options": c.Options.model_json_schema()}
                for n, c in exporters.items()
            },
        }

    @app.post("/jobs", status_code=status.HTTP_201_CREATED, dependencies=[Depends(auth)])
    async def submit(job: JobRequest, request: Request, s: JobStore = Depends(store)) -> dict[str, Any]:
        settings: Settings = request.app.state.settings
        spec = JobSpec.model_validate(job.model_dump(mode="json", exclude={"priority"}))
        ctx = RunContext(
            job_id="check", output_dir=settings.output_dir, trusted=False,
            database_url=settings.database_url, block_private_networks=settings.block_private_networks,
            allow_custom_dsn=settings.allow_custom_dsn,
        )
        try:
            await preflight(spec, ctx)
        except ValueError as e:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(e)) from None
        if await s.count_pending() >= settings.max_pending_jobs:
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "queue is full, try again later")
        job_id = await s.enqueue(spec.model_dump(mode="json"), priority=job.priority)
        return {"id": job_id, "status": "queued", "status_url": f"/jobs/{job_id}", "results_url": f"/jobs/{job_id}/results"}

    @app.get("/jobs", dependencies=[Depends(auth)])
    async def list_jobs(
        status_: JobStatus | None = Query(None, alias="status"),
        limit: int = Query(50, ge=1, le=500),
        offset: int = Query(0, ge=0),
        s: JobStore = Depends(store),
    ) -> list[dict[str, Any]]:
        return await s.list(status_, limit, offset)

    @app.get("/jobs/{job_id}", dependencies=[Depends(auth)])
    async def get_job(job_id: str, s: JobStore = Depends(store)) -> dict[str, Any]:
        job = await s.get(_uuid(job_id))
        if not job:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
        return job

    @app.get("/jobs/{job_id}/results", dependencies=[Depends(auth)])
    async def job_results(
        job_id: str,
        kind: str | None = None,
        after_id: int = Query(0, ge=0, description="return results with id > after_id (paging)"),
        limit: int = Query(500, ge=1, le=5000),
        s: JobStore = Depends(store),
    ) -> dict[str, Any]:
        jid = _uuid(job_id)
        job = await s.get(jid)
        if not job:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
        rows = await s.results(jid, kind, after_id, limit)
        return {
            "job_id": jid,
            "status": job["status"],
            "results": rows,
            "next_after_id": rows[-1]["id"] if len(rows) == limit else None,
        }

    @app.get("/jobs/{job_id}/export", dependencies=[Depends(auth)])
    async def export_job(
        job_id: str,
        format: Literal["csv", "jsonl", "json"] = "csv",
        kind: str | None = Query(None, description="only this extractor, e.g. emails"),
        s: JobStore = Depends(store),
    ) -> Response:
        """Download all results of a job as one file."""
        jid = _uuid(job_id)
        if not await s.get(jid):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
        rows: list[dict[str, Any]] = []
        after = 0
        while True:
            page = await s.results(jid, kind, after, 5000)
            rows.extend(page)
            if len(page) < 5000:
                break
            after = page[-1]["id"]
        body = render_export(rows, format)
        name = f"job-{jid[:8]}{'-' + kind if kind else ''}.{format}"
        media = {"csv": "text/csv; charset=utf-8", "jsonl": "application/x-ndjson", "json": "application/json"}[format]
        return Response(body, media_type=media, headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @app.post("/jobs/{job_id}/cancel", dependencies=[Depends(auth)])
    async def cancel_job(job_id: str, s: JobStore = Depends(store)) -> dict[str, Any]:
        new = await s.cancel(_uuid(job_id))
        if new is None:
            raise HTTPException(status.HTTP_409_CONFLICT, "job not found or already finished")
        return {"id": job_id, "status": new if new == "cancelled" else "cancelling"}

    @app.delete("/jobs/{job_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(auth)])
    async def delete_job(job_id: str, s: JobStore = Depends(store)) -> None:
        if not await s.delete(_uuid(job_id)):
            raise HTTPException(status.HTTP_409_CONFLICT, "job not found or still running (cancel it first)")

    return app


def _uuid(value: str) -> str:
    import uuid

    try:
        return str(uuid.UUID(value))
    except ValueError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found") from None


app = create_app()
