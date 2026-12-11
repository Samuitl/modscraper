"""Page -> extractors -> dedupe -> batches -> exporters.

The pipeline knows nothing about Crawlee: the fetcher calls :meth:`Pipeline.process`
for every page, which makes the pipeline easy to test and to reuse.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any

from .exporters.base import Exporter, RunContext
from .extractors.base import Extractor
from .page import Page
from .records import Record
from .registry import exporters as exporter_registry
from .registry import extractors as extractor_registry
from .schema import JobSpec

log = logging.getLogger(__name__)


@dataclass
class Stats:
    pages_ok: int = 0
    pages_failed: int = 0
    records: int = 0
    duplicates: int = 0
    extractor_errors: int = 0
    by_kind: dict[str, int] = field(default_factory=dict)
    failed_urls: list[str] = field(default_factory=list)
    timed_out: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "pages_ok": self.pages_ok,
            "pages_failed": self.pages_failed,
            "records": self.records,
            "duplicates": self.duplicates,
            "extractor_errors": self.extractor_errors,
            "by_kind": self.by_kind,
            "failed_urls": self.failed_urls[:50],
            "timed_out": self.timed_out,
        }


def build_extractors(spec: JobSpec) -> list[Extractor]:
    return [extractor_registry.get(e.name).from_options(e.options) for e in spec.extract]


def build_exporters(spec: JobSpec, ctx: RunContext) -> list[Exporter]:
    """Instantiate exporters; raises UnsafeOutput if one is not allowed in ``ctx``."""
    out = []
    for o in spec.output:
        cls = exporter_registry.get(o.type)
        opts = cls.Options.model_validate(o.options)
        cls.check(opts, ctx)
        out.append(cls(opts, ctx))
    return out


class Pipeline:
    def __init__(self, job_id: str, extractors: list[Extractor], sinks: list[Exporter], batch_size: int = 200) -> None:
        self.job_id = job_id
        self.extractors = extractors
        self.sinks = sinks
        self.batch_size = batch_size
        self.stats = Stats()
        self._seen: set[tuple[str, str]] = set()
        self._buf: list[Record] = []
        self._lock = asyncio.Lock()
        self._opened: list[Exporter] = []

    async def open(self) -> None:
        for s in self.sinks:
            await s.open()
            self._opened.append(s)

    def _extract(self, page: Page) -> list[tuple[Extractor, dict[str, Any]]]:
        """Runs in a thread: HTML parsing is CPU bound."""
        found = []
        for ex in self.extractors:
            try:
                for data in ex.extract(page):
                    found.append((ex, data))
            except Exception:
                self.stats.extractor_errors += 1
                log.exception("extractor %s failed on %s", ex.name, page.url)
        return found

    async def process(self, page: Page) -> int:
        found = await asyncio.to_thread(self._extract, page)
        new = 0
        async with self._lock:
            self.stats.pages_ok += 1
            for ex, data in found:
                if ex.dedupe:
                    k = (ex.name, ex.key(data))
                    if k in self._seen:
                        self.stats.duplicates += 1
                        continue
                    self._seen.add(k)
                self._buf.append(Record(kind=ex.name, url=page.url, data=data, job_id=self.job_id))
                self.stats.by_kind[ex.name] = self.stats.by_kind.get(ex.name, 0) + 1
                new += 1
            self.stats.records += new
            if len(self._buf) >= self.batch_size:
                await self._flush_locked()
        return new

    def page_failed(self, url: str) -> None:
        self.stats.pages_failed += 1
        if len(self.stats.failed_urls) < 50:
            self.stats.failed_urls.append(url)

    async def _flush_locked(self) -> None:
        if not self._buf:
            return
        batch, self._buf = self._buf, []
        for s in self.sinks:
            await s.write(batch)

    async def flush(self) -> None:
        async with self._lock:
            await self._flush_locked()

    async def close(self, failed: bool = False) -> None:
        """Flush and close all exporters. Closing errors are collected and re-raised."""
        errors: list[BaseException] = []
        if not failed:
            try:
                await self.flush()
            except Exception as e:
                errors.append(e)
                failed = True
        for s in self._opened:
            try:
                await s.close(failed=failed)
            except Exception as e:
                log.exception("closing exporter %s failed", s.name)
                errors.append(e)
        if errors:
            raise errors[0]

    def outputs(self) -> list[dict[str, Any]]:
        return [s.describe() for s in self.sinks]
