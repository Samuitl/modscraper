"""The job spec: one format for CLI, config files, the API and discovery scripts.

Example::

    {
      "urls": ["https://example.com"],
      "fetcher": "auto",
      "crawl": {"max_depth": 1, "max_pages": 30},
      "extract": ["emails", "phones", {"name": "images", "options": {"min_size": 100}}],
      "output": ["json:{job_id}.json", {"type": "webhook", "options": {"url": "https://my.app/hook"}}]
    }
"""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator, model_validator

from .registry import exporters, extractors, load_builtins

load_builtins()


class CrawlSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    #: 0 = only the given URLs; 1 = also pages linked from them; ...
    max_depth: int = Field(0, ge=0, le=10)
    #: hard limit of pages per job
    max_pages: int = Field(50, ge=1, le=100_000)
    #: which links to follow (Crawlee enqueue strategy)
    strategy: Literal["same-domain", "same-hostname", "same-origin", "all"] = "same-domain"
    #: only follow links matching one of these; glob ("https://**/kontakt*") or "re:<regex>"
    include: list[str] = []
    exclude: list[str] = []
    respect_robots_txt: bool = True
    max_concurrency: int = Field(5, ge=1, le=100)
    max_requests_per_minute: int = Field(120, ge=1, le=100_000)
    max_retries: int = Field(2, ge=0, le=10)
    #: per page handler timeout
    page_timeout_s: int = Field(60, ge=5, le=600)
    #: whole job timeout; the job ends as "partial" when it is hit
    timeout_s: int = Field(900, ge=10, le=86_400)

    @field_validator("include", "exclude")
    @classmethod
    def _patterns(cls, v: list[str]) -> list[str]:
        for p in v:
            if p.startswith("re:"):
                try:
                    re.compile(p[3:])
                except re.error as e:
                    raise ValueError(f"invalid regex {p!r}: {e}") from None
        return v


class PageAction(BaseModel):
    """A browser step run on every page before extraction (fetcher "browser" only).

    click     click ``selector`` up to ``repeat`` times, waiting ``wait_ms`` after each click;
              stops early when the element is gone or hidden ("load more" buttons)
    scroll    scroll to the bottom ``repeat`` times (infinite scroll / lazy images)
    wait      wait ``wait_ms``
    wait_for  wait until ``selector`` is visible (at most ``wait_ms``)
    """

    model_config = ConfigDict(extra="forbid")
    type: Literal["click", "scroll", "wait", "wait_for"]
    selector: str | None = None
    repeat: int = Field(1, ge=1, le=200)
    wait_ms: int = Field(1000, ge=0, le=60_000)
    #: a missing element is not an error (the page simply has no button)
    optional: bool = True

    @model_validator(mode="after")
    def _needs_selector(self) -> "PageAction":
        if self.type in ("click", "wait_for") and not self.selector:
            raise ValueError(f"action '{self.type}' needs a selector")
        return self


class ExtractorSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    options: dict[str, Any] = {}


class OutputSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: str
    options: dict[str, Any] = {}


def _parse_output_shorthand(value: str) -> dict[str, Any]:
    """``"json:out.json"`` -> ``{"type": "json", "options": {"path": "out.json"}}``."""
    typ, sep, rest = value.partition(":")
    if typ not in exporters:
        raise ValueError(f"unknown output '{typ}' (known: {', '.join(exporters.names())})")
    if not sep:
        return {"type": typ, "options": {}}
    field = exporters.get(typ).shorthand_field
    if not field:
        raise ValueError(f"output '{typ}' takes no shorthand value; use {{'type': ..., 'options': ...}}")
    return {"type": typ, "options": {field: rest}}


class JobSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    urls: list[HttpUrl] = Field(min_length=1, max_length=10_000)
    #: http = plain HTTP (fast) - browser = Playwright/Chromium - auto = HTTP, browser when needed
    fetcher: Literal["http", "browser", "auto"] = "auto"
    crawl: CrawlSpec = CrawlSpec()
    #: browser steps before extraction, e.g. clicking "load more" (needs fetcher "browser")
    actions: list[PageAction] = []
    #: run the actions only on pages whose URL matches this regex (default: all pages)
    actions_url_pattern: str | None = None
    #: extractor names, "all", or {"name": ..., "options": {...}}
    extract: list[ExtractorSpec] = Field(min_length=1)
    #: where results go; jobs run by the worker are also always stored for GET /jobs/{id}/results
    output: list[OutputSpec] = []
    #: own proxies for this job, rotated by Crawlee; replace the server default (PROXY_URLS)
    proxy_urls: list[str] = []
    #: use the server default proxies (PROXY_URLS) when the job has none of its own
    use_default_proxy: bool = True
    #: free metadata, passed to exporters (e.g. {"campaign": "wien-tischler"})
    tags: dict[str, str] = {}

    @field_validator("extract", mode="before")
    @classmethod
    def _expand_extract(cls, v: Any) -> Any:
        if isinstance(v, (str, dict)):
            v = [v]
        out: list[Any] = []
        for item in v or []:
            if item == "all":
                out.extend({"name": n} for n, c in extractors.items() if c.in_all)
            elif isinstance(item, str):
                out.append({"name": item})
            else:
                out.append(item)
        # drop duplicates of plain names, keep the first
        seen, uniq = set(), []
        for item in out:
            key = item["name"] if isinstance(item, dict) and not item.get("options") else id(item)
            if key in seen:
                continue
            seen.add(key)
            uniq.append(item)
        return uniq

    @field_validator("output", mode="before")
    @classmethod
    def _expand_output(cls, v: Any) -> Any:
        if v is None:
            return []
        if isinstance(v, (str, dict)):
            v = [v]
        return [_parse_output_shorthand(i) if isinstance(i, str) else i for i in v]

    @field_validator("proxy_urls")
    @classmethod
    def _proxies(cls, v: list[str]) -> list[str]:
        for p in v:
            if not re.match(r"^(https?|socks5)://", p):
                raise ValueError(f"proxy must start with http://, https:// or socks5://: {p}")
        return v

    @model_validator(mode="after")
    def _check_actions(self) -> "JobSpec":
        if self.actions and self.fetcher != "browser":
            raise ValueError('"actions" need "fetcher": "browser" (clicking requires a real browser)')
        if self.actions_url_pattern:
            try:
                re.compile(self.actions_url_pattern)
            except re.error as e:
                raise ValueError(f"invalid actions_url_pattern: {e}") from None
        return self

    @model_validator(mode="after")
    def _check_plugins(self) -> "JobSpec":
        for e in self.extract:
            cls = extractors.get(e.name)
            cls.Options.model_validate(e.options)
        for o in self.output:
            cls = exporters.get(o.type)
            cls.Options.model_validate(o.options)
        return self

    def start_urls(self) -> list[str]:
        return [str(u) for u in self.urls]
