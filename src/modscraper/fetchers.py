"""Crawlee glue: the only module that imports Crawlee.

fetcher "http"    -> BeautifulSoupCrawler (plain HTTP, fast, no JavaScript)
fetcher "browser" -> PlaywrightCrawler   (headless Chromium, runs JavaScript)
fetcher "auto"    -> HTTP first; only pages that look JavaScript-rendered are re-fetched
                     with Chromium (no machine-learning deps, runs on old CPUs)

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


_SPA_ROOT = re.compile(
    r"<(div|main|app-root)[^>]*\bid=[\"'](?:root|app|__next|__nuxt|svelte|q-app)[\"'][^>]*>\s*</\1>", re.I
)
_NOSCRIPT_JS = re.compile(r"<noscript[^>]*>.{0,400}?(javascript|\bjs\b)", re.I | re.S)


def needs_browser(page: Page) -> bool:
    """Heuristic for "auto": does this HTTP response only make sense after running JavaScript?"""
    text_len = len(page.text)
    if text_len >= 1500:
        return False
    html = page.html
    if _SPA_ROOT.search(html):
        return True
    if text_len < 200 and "<script" in html.lower():
        return True
    return text_len < 600 and bool(_NOSCRIPT_JS.search(html))


async def crawl(spec: JobSpec, pipeline: Pipeline, run_id: str, proxy_urls: list[str] | None = None) -> None:
    """Fetch everything the spec asks for and feed each page to ``pipeline``.

    fetcher "auto" crawls with plain HTTP first and re-fetches only the pages that
    look JavaScript-rendered (:func:`needs_browser`) with Chromium. If the browser is
    not available, the HTTP version of those pages is used.

    Stops after ``crawl.timeout_s``; then ``pipeline.stats.timed_out`` is set and
    the results collected so far are kept.
    """
    from crawlee import ConcurrencySettings
    from crawlee.storages import RequestQueue

    c = spec.crawl
    queues: list[Any] = []
    proxy_conf = None
    if proxy_urls:
        from crawlee.proxy_configuration import ProxyConfiguration

        proxy_conf = ProxyConfiguration(proxy_urls=proxy_urls)

    async def options(name: str, max_pages: int, max_depth: int) -> dict[str, Any]:
        queue = await RequestQueue.open(alias=f"job-{run_id}-{name}")
        queues.append(queue)
        opts: dict[str, Any] = {
            "request_manager": queue,
            "max_requests_per_crawl": max_pages,
            "max_crawl_depth": max_depth,
            "max_request_retries": c.max_retries,
            "respect_robots_txt_file": c.respect_robots_txt,
            "request_handler_timeout": timedelta(seconds=c.page_timeout_s),
            "concurrency_settings": ConcurrencySettings(
                max_concurrency=c.max_concurrency,
                max_tasks_per_minute=c.max_requests_per_minute,
            ),
            "configure_logging": False,
        }
        if proxy_conf is not None:
            opts["proxy_configuration"] = proxy_conf
        return opts

    seen: set[str] = set()  # pages already handled; links to them are not queued again

    def skip_seen(request_options: Any) -> Any:
        url = request_options.get("url") if isinstance(request_options, dict) else getattr(request_options, "url", None)
        return "skip" if url in seen else "unchanged"

    enqueue_kwargs: dict[str, Any] = {"strategy": c.strategy, "transform_request_function": skip_seen}
    if c.include:
        enqueue_kwargs["include"] = _patterns(c.include)
    if c.exclude:
        enqueue_kwargs["exclude"] = _patterns(c.exclude)

    deferred: dict[str, tuple[Page, int]] = {}  # auto: pages to re-fetch with the browser
    browser_done: set[str] = set()

    async def handle(context: Any, html: str, status: int | None, *, may_defer: bool = False) -> None:
        req = context.request
        depth = getattr(req, "crawl_depth", 0) or 0
        url = getattr(req, "loaded_url", None) or req.url
        seen.update((req.url, url))
        page = Page(url=url, html=html, status=status, depth=depth)
        if may_defer and needs_browser(page):
            deferred[req.url] = (page, depth)
            return
        await pipeline.process(page)
        if c.max_depth > 0:
            await context.enqueue_links(**enqueue_kwargs)

    async def failed(context: Any, error: Exception) -> None:
        log.warning("giving up on %s: %s", context.request.url, error)
        pipeline.page_failed(context.request.url)

    async def http_crawler(*, may_defer: bool) -> Any:
        from crawlee.crawlers import BeautifulSoupCrawler, BeautifulSoupCrawlingContext

        crawler = BeautifulSoupCrawler(parser="lxml", **await options("http", c.max_pages, c.max_depth))

        @crawler.router.default_handler
        async def handle_http(context: BeautifulSoupCrawlingContext) -> None:
            status = getattr(getattr(context, "http_response", None), "status_code", None)
            await handle(context, str(context.soup), status, may_defer=may_defer)

        crawler.failed_request_handler(failed)
        return crawler

    async def browser_crawler(max_pages: int, max_depth: int, *, fallback: bool) -> Any:
        from crawlee.crawlers import PlaywrightCrawler, PlaywrightCrawlingContext

        crawler = PlaywrightCrawler(headless=True, browser_type="chromium",
                                    **await options("browser", max_pages, max_depth))
        actions_rx = re.compile(spec.actions_url_pattern) if spec.actions_url_pattern else None

        @crawler.router.default_handler
        async def handle_browser(context: PlaywrightCrawlingContext) -> None:
            status = getattr(getattr(context, "response", None), "status", None)
            url = context.request.url
            if spec.actions and (actions_rx is None or actions_rx.search(url)):
                await run_actions(context.page, spec.actions, url)
            browser_done.add(url)
            await handle(context, await context.page.content(), status)

        if fallback:
            async def browser_failed(context: Any, error: Exception) -> None:
                log.warning("browser could not load %s (%s), using the HTTP version", context.request.url, error)
            crawler.failed_request_handler(browser_failed)
        else:
            crawler.failed_request_handler(failed)
        return crawler

    async def run_all() -> None:
        if spec.fetcher == "http":
            await (await http_crawler(may_defer=False)).run(spec.start_urls())
            return
        if spec.fetcher == "browser":
            await (await browser_crawler(c.max_pages, c.max_depth, fallback=False)).run(spec.start_urls())
            return

        # auto: HTTP first, then the browser only where needed
        await (await http_crawler(may_defer=True)).run(spec.start_urls())
        if not deferred:
            return
        used = pipeline.stats.pages_ok + pipeline.stats.pages_failed
        budget = max(len(deferred), c.max_pages - used)
        depth_left = max(0, c.max_depth - min(d for _, d in deferred.values()))
        log.info("job %s: %d page(s) need JavaScript, loading them with the browser", run_id, len(deferred))
        try:
            await (await browser_crawler(budget, depth_left, fallback=True)).run(list(deferred))
        except Exception as e:  # browser missing (INSTALL_BROWSERS=0) or not startable
            log.warning("browser unavailable (%s: %s); using HTTP versions", type(e).__name__, e)
        for url, (page, _) in deferred.items():
            if url not in browser_done:
                await pipeline.process(page)

    try:
        await asyncio.wait_for(run_all(), timeout=c.timeout_s)
    except asyncio.TimeoutError:
        log.warning("job %s hit its timeout of %ss, keeping partial results", run_id, c.timeout_s)
        pipeline.stats.timed_out = True
    finally:
        for q in queues:
            try:
                await q.drop()
            except Exception:  # pragma: no cover - cleanup only
                log.debug("could not drop request queue", exc_info=True)
