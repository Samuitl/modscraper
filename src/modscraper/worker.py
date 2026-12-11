"""Worker: takes jobs from the PostgreSQL queue and runs them one at a time.

Scale out by starting more workers (``docker compose up --scale worker=4``).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import socket
from typing import Any

from pydantic import ValidationError

from .config import Settings
from .exporters.base import RunContext, UnsafeOutput
from .netguard import UnsafeURL
from .registry import load_plugins
from .runner import run_job
from .schema import JobSpec
from .store import JobStore, ResultSink

log = logging.getLogger("modscraper.worker")


class Worker:
    def __init__(self, settings: Settings, store: JobStore) -> None:
        self.settings = settings
        self.store = store
        self.worker_id = f"{socket.gethostname()}-{os.getpid()}"
        self._stop = asyncio.Event()
        self._current: asyncio.Task[Any] | None = None
        self._shutdown_requested = False

    def request_stop(self) -> None:
        if self._stop.is_set():
            return
        log.info("stopping: current job is handed back to the queue")
        self._shutdown_requested = True
        self._stop.set()
        if self._current and not self._current.done():
            self._current.cancel()

    async def run(self) -> None:
        log.info("worker %s ready", self.worker_id)
        while not self._stop.is_set():
            job = await self.store.claim(self.worker_id, self.settings.stale_seconds)
            if not job:
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._stop.wait(), timeout=self.settings.poll_seconds)
                continue
            await self._handle(job)

    async def _handle(self, job: dict[str, Any]) -> None:
        job_id = str(job["id"])
        if job.get("cancel_requested"):
            # cancelled while its previous worker was stuck or restarting
            await self.store.finish(job_id, "cancelled", None, "cancelled via API")
            return
        if job["attempts"] > self.settings.max_attempts:
            await self.store.finish(job_id, "failed", None, f"gave up after {self.settings.max_attempts} attempts")
            return
        try:
            spec = JobSpec.model_validate(job["spec"])
        except ValidationError as e:
            await self.store.finish(job_id, "failed", None, f"invalid spec: {e}")
            return

        log.info("job %s started (attempt %s)", job_id, job["attempts"])
        ctx = RunContext(
            job_id=job_id,
            output_dir=self.settings.output_dir,
            trusted=False,
            database_url=self.settings.database_url,
            block_private_networks=self.settings.block_private_networks,
            allow_custom_dsn=self.settings.allow_custom_dsn,
            default_proxy_urls=self.settings.proxy_urls,
            tags=spec.tags,
        )
        await self.store.clear_results(job_id)  # a retried job starts clean
        self._current = asyncio.create_task(run_job(spec, ctx, extra_sinks=[ResultSink(self.store, ctx)]))
        beat = asyncio.create_task(self._heartbeat(job_id, self._current))
        cancelled_by_user = False
        try:
            stats = await self._current
            status = "partial" if stats.get("timed_out") or stats.get("pages_failed") else "done"
            await self.store.finish(job_id, status, stats)
            log.info("job %s %s: %s records from %s pages", job_id, status, stats["records"], stats["pages_ok"])
        except asyncio.CancelledError:
            cancelled_by_user = not self._shutdown_requested
            if cancelled_by_user:
                await self.store.finish(job_id, "cancelled", None, "cancelled via API")
                log.info("job %s cancelled", job_id)
            else:
                await self.store.requeue(job_id)
        except (UnsafeOutput, UnsafeURL) as e:
            await self.store.finish(job_id, "failed", None, f"rejected: {e}")
        except Exception as e:
            log.exception("job %s failed", job_id)
            await self.store.finish(job_id, "failed", None, f"{type(e).__name__}: {e}")
        finally:
            beat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await beat
            self._current = None

    async def _heartbeat(self, job_id: str, task: asyncio.Task[Any]) -> None:
        while not task.done():
            await asyncio.sleep(self.settings.heartbeat_seconds)
            try:
                if await self.store.heartbeat(job_id, self.worker_id):
                    log.info("cancel requested for job %s", job_id)
                    task.cancel()
                    return
            except Exception:
                log.warning("heartbeat failed for job %s", job_id, exc_info=True)


async def main_async(settings: Settings) -> None:
    load_plugins()
    settings.output_dir.mkdir(parents=True, exist_ok=True)
    store = await JobStore.connect(settings.require_db(), min_size=1, max_size=4)
    worker = Worker(settings, store)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):  # Windows
            loop.add_signal_handler(sig, worker.request_stop)
    try:
        await worker.run()
    finally:
        await store.close()
