"""Run one job end to end: build plugins, crawl, close outputs, return stats."""

from __future__ import annotations

import logging
import time
from typing import Any

from .exporters.base import Exporter, RunContext
from .netguard import check_public_urls
from .pipeline import Pipeline, build_exporters, build_extractors
from .schema import JobSpec

log = logging.getLogger(__name__)


async def preflight(spec: JobSpec, ctx: RunContext) -> None:
    """Checks that must pass before an untrusted job may run (raises ValueError)."""
    build_exporters(spec, ctx)  # runs each exporter's check()
    if not ctx.trusted and ctx.block_private_networks:
        await check_public_urls(spec.start_urls())
        for p in spec.proxy_urls:
            await check_public_urls([p.replace("socks5://", "http://", 1)])


def effective_proxies(spec: JobSpec, ctx: RunContext) -> list[str]:
    if spec.proxy_urls:
        return list(spec.proxy_urls)
    return list(ctx.default_proxy_urls) if spec.use_default_proxy else []


async def run_job(spec: JobSpec, ctx: RunContext, extra_sinks: list[Exporter] | None = None) -> dict[str, Any]:
    from .fetchers import crawl  # imports Crawlee

    await preflight(spec, ctx)
    proxies = effective_proxies(spec, ctx)
    if proxies:
        log.info("job %s uses %d proxy URL(s)", ctx.job_id, len(proxies))
    sinks = build_exporters(spec, ctx) + list(extra_sinks or [])
    pipeline = Pipeline(ctx.job_id, build_extractors(spec), sinks)
    started = time.monotonic()
    failed = True
    try:
        await pipeline.open()
        await crawl(spec, pipeline, ctx.job_id, proxies)
        failed = False
    finally:
        try:
            await pipeline.close(failed=failed)
        except Exception:
            if not failed:
                raise
            log.exception("closing outputs after failure")
    result = pipeline.stats.to_dict()
    result["duration_s"] = round(time.monotonic() - started, 1)
    result["outputs"] = pipeline.outputs()
    return result
