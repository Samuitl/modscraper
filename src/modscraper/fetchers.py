"""Crawlee glue: the only module that imports Crawlee.

fetcher "http"    -> BeautifulSoupCrawler (plain HTTP, fast, no JavaScript)
fetcher "browser" -> PlaywrightCrawler   (headless Chromium, runs JavaScript)
fetcher "auto"    -> AdaptivePlaywrightCrawler (learns per site whether HTTP is enough)

Every fetched page becomes a :class:`~modscraper.page.Page` and goes to the
pipeline; link following (depth, strategy, include/exclude) is done by Crawlee.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from datetime import timedelta
from typing import Any

from .page import Page
from .pipeline import Pipeline
from .schema import JobSpec, PageAction

log = logging.getLogger(__name__)


_INLINE_FLAGS = re.compile(r"^\(\?[aiLmsux]+\)")


def search_pattern(expr: str) -> re.Pattern[str]:
    """Crawlee applies ``pattern.match`` (anchored at the URL start). Job specs use
    search semantics ("re:impressum" matches anywhere), so prefix ``.*?``."""
    flags = re.compile(expr).flags
    body = _INLINE_FLAGS.sub("", expr)
    return re.compile(r".*?(?:" + body + ")", flags)


def _patterns(items: list[str]) -> list[Any]:
    from crawlee import Glob

    return [search_pattern(p[3:]) if p.startswith("re:") else Glob(p) for p in items]


async def run_actions(page: Any, actions: list[PageAction], url: str) -> dict[str, int]:
    """Run browser steps on a Playwright page. Returns how often each step ran."""
    done: dict[str, int] = {}
    for i, a in enumerate(actions):
        key = f"{i}:{a.type}"
        done[key] = 0
        if a.type == "wait":
            await page.wait_for_timeout(a.wait_ms)
            done[key] = 1
        elif a.type == "scroll":
            for _ in range(a.repeat):
                await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                await page.wait_for_timeout(a.wait_ms)
                done[key] += 1
        elif a.type == "wait_for":
            try:
                await page.locator(a.selector).first.wait_for(state="visible", timeout=a.wait_ms or 1)
                done[key] = 1
            except Exception:
                if not a.optional:
                    raise
        elif a.type == "click":
            loc = page.locator(a.selector).first
            for _ in range(a.repeat):
                try:
                    if not await loc.count() or not await loc.is_visible():
                        break
                    await loc.scroll_into_view_if_needed(timeout=5000)
                    await loc.click(timeout=10_000)
                except Exception:
                    if not a.optional and done[key] == 0:
                        raise
                    break
                done[key] += 1
                await page.wait_for_timeout(a.wait_ms)
                # give XHR requests triggered by the click a chance to finish
                with contextlib.suppress(Exception):
                    await page.wait_for_load_state("networkidle", timeout=5000)
            if done[key] == 0 and not a.optional:
                raise RuntimeError(f"action click: '{a.selector}' not found on {url}")
    log.debug("actions on %s: %s", url, done)
    return done


async def crawl(spec: JobSpec, pipeline: Pipeline, run_id: str, proxy_urls: list[str] | None = None) -> None:
    """Fetch everything the spec asks for and feed each page to ``pipeline``.

    Stops after ``crawl.timeout_s``; then ``pipeline.stats.timed_out`` is set and
    the results collected so far are kept.
    """
    from crawlee import ConcurrencySettings
    from crawlee.storages import RequestQueue

    c = spec.crawl
    queue = await RequestQueue.open(alias=f"job-{run_id}")

    common: dict[str, Any] = {
        "request_manager": queue,
        "max_requests_per_crawl": c.max_pages,
        "max_crawl_depth": c.max_depth,
        "max_request_retries": c.max_retries,
        "respect_robots_txt_file": c.respect_robots_txt,
        "request_handler_timeout": timedelta(seconds=c.page_timeout_s),
        "concurrency_settings": ConcurrencySettings(
            max_concurrency=c.max_concurrency,
            max_tasks_per_minute=c.max_requests_per_minute,
        ),
        "configure_logging": False,
    }
    if proxy_urls:
        from crawlee.proxy_configuration import ProxyConfiguration

        common["proxy_configuration"] = ProxyConfiguration(proxy_urls=proxy_urls)

    enqueue_kwargs: dict[str, Any] = {"strategy": c.strategy}
    if c.include:
        enqueue_kwargs["include"] = _patterns(c.include)
    if c.exclude:
        enqueue_kwargs["exclude"] = _patterns(c.exclude)

    async def after_page(context: Any, html: str, status: int | None) -> None:
        req = context.request
        depth = getattr(req, "crawl_depth", 0) or 0
        url = getattr(req, "loaded_url", None) or req.url
        await pipeline.process(Page(url=url, html=html, status=status, depth=depth))
        if c.max_depth > 0:
            await context.enqueue_links(**enqueue_kwargs)

    if spec.fetcher == "http":
        from crawlee.crawlers import BeautifulSoupCrawler, BeautifulSoupCrawlingContext

        crawler: Any = BeautifulSoupCrawler(parser="lxml", **common)

        @crawler.router.default_handler
        async def handle_http(context: BeautifulSoupCrawlingContext) -> None:
            status = getattr(getattr(context, "http_response", None), "status_code", None)
            await after_page(context, str(context.soup), status)

    elif spec.fetcher == "browser":
        from crawlee.crawlers import PlaywrightCrawler, PlaywrightCrawlingContext

        crawler = PlaywrightCrawler(headless=True, browser_type="chromium", **common)

        actions_rx = re.compile(spec.actions_url_pattern) if spec.actions_url_pattern else None

        @crawler.router.default_handler
        async def handle_browser(context: PlaywrightCrawlingContext) -> None:
            status = getattr(getattr(context, "response", None), "status", None)
            url = context.request.url
            if spec.actions and (actions_rx is None or actions_rx.search(url)):
                await run_actions(context.page, spec.actions, url)
            await after_page(context, await context.page.content(), status)

    else:
        from crawlee.crawlers import AdaptivePlaywrightCrawler, AdaptivePlaywrightCrawlingContext

        crawler = AdaptivePlaywrightCrawler.with_beautifulsoup_static_parser(
            playwright_crawler_specific_kwargs={"headless": True, "browser_type": "chromium"},
            **common,
        )

        @crawler.router.default_handler
        async def handle_adaptive(context: AdaptivePlaywrightCrawlingContext) -> None:
            # parsed_content is a BeautifulSoup object in both modes
            await after_page(context, str(context.parsed_content), None)

    @crawler.failed_request_handler
    async def failed(context: Any, error: Exception) -> None:
        log.warning("giving up on %s: %s", context.request.url, error)
        pipeline.page_failed(context.request.url)

    try:
        await asyncio.wait_for(crawler.run(spec.start_urls()), timeout=c.timeout_s)
    except asyncio.TimeoutError:
        log.warning("job %s hit its timeout of %ss, keeping partial results", run_id, c.timeout_s)
        pipeline.stats.timed_out = True
    finally:
        try:
            await queue.drop()
        except Exception:  # pragma: no cover - cleanup only
            log.debug("could not drop request queue", exc_info=True)
