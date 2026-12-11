import asyncio
import csv
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from modscraper.exporters.base import RunContext, UnsafeOutput
from modscraper.netguard import UnsafeURL, check_public_url
from modscraper.page import Page
from modscraper.pipeline import Pipeline, build_exporters, build_extractors
from modscraper.schema import JobSpec


def test_shorthands_and_all():
    s = JobSpec.model_validate({
        "urls": ["https://example.com"],
        "extract": ["all", "emails"],
        "output": ["json:a.json", "postgres:leads", "webhook:https://hooks.example.com/x"],
    })
    names = [e.name for e in s.extract]
    assert "css" not in names and names.count("emails") == 1
    assert s.output[0].options == {"path": "a.json"}
    assert s.output[1].options == {"table": "leads"}
    assert s.output[2].type == "webhook"


@pytest.mark.parametrize("bad", [
    {"urls": [], "extract": ["emails"]},
    {"urls": ["ftp://x.at"], "extract": ["emails"]},
    {"urls": ["https://x.at"], "extract": ["nope"]},
    {"urls": ["https://x.at"], "extract": [{"name": "emails", "options": {"typo": 1}}]},
    {"urls": ["https://x.at"], "extract": ["emails"], "output": ["nope:x"]},
    {"urls": ["https://x.at"], "extract": ["emails"], "output": ["postgres:drop table;"]},
    {"urls": ["https://x.at"], "extract": ["emails"], "crawl": {"include": ["re:("]}},
    {"urls": ["https://x.at"], "extract": ["css"]},
])
def test_invalid_specs(bad):
    with pytest.raises(ValidationError):
        JobSpec.model_validate(bad)


def test_untrusted_paths(tmp_path: Path):
    ctx = RunContext(job_id="j1", output_dir=tmp_path, trusted=False)
    for path in ["/etc/x.json", "../x.json", "a/../../x.json"]:
        spec = JobSpec.model_validate({"urls": ["https://x.at"], "extract": ["emails"], "output": [f"json:{path}"]})
        with pytest.raises(UnsafeOutput):
            build_exporters(spec, ctx)
    spec = JobSpec.model_validate({"urls": ["https://x.at"], "extract": ["emails"],
                                   "output": [{"type": "postgres", "options": {"dsn": "postgresql://h/db"}}]})
    with pytest.raises(UnsafeOutput):
        build_exporters(spec, RunContext(job_id="j", trusted=False, database_url="postgresql://x"))


def test_netguard():
    for url in ["http://127.0.0.1/", "http://localhost:8000/", "http://10.0.0.5/", "http://[::1]/",
                "http://169.254.169.254/latest", "file:///etc/passwd", "http://192.168.1.1/"]:
        with pytest.raises(UnsafeURL):
            check_public_url(url)
    check_public_url("https://93.184.215.14/")


def test_search_pattern():
    from modscraper.fetchers import search_pattern

    p = search_pattern("(?i)(impressum|kontakt)")
    assert p.match("https://firma.at/de/IMPRESSUM")
    assert not p.match("https://firma.at/produkte")


def test_pipeline_dedupes_and_writes_all_formats(tmp_path: Path):
    spec = JobSpec.model_validate({
        "urls": ["https://a.at"],
        "extract": ["emails", "phones"],
        "output": ["jsonl:out.jsonl", "json:out.json", "csv:out.csv", "sqlite:out.sqlite"],
    })
    ctx = RunContext(job_id="job1", output_dir=tmp_path, trusted=False)
    pipe = Pipeline("job1", build_extractors(spec), build_exporters(spec, ctx), batch_size=2)

    async def go():
        await pipe.open()
        await pipe.process(Page("https://a.at/", '<a href="mailto:x@a.at">m</a> Tel: 01 234 5678'))
        await pipe.process(Page("https://a.at/kontakt", "x@a.at y@a.at"))
        await pipe.close()

    asyncio.run(go())
    assert pipe.stats.records == 3 and pipe.stats.duplicates == 1 and pipe.stats.pages_ok == 2

    lines = [json.loads(l) for l in (tmp_path / "out.jsonl").read_text().splitlines()]
    assert {l["data"].get("email") for l in lines} == {"x@a.at", "y@a.at", None}
    assert len(json.loads((tmp_path / "out.json").read_text())) == 3
    rows = list(csv.DictReader((tmp_path / "out.csv").open(encoding="utf-8-sig")))
    assert {"kind", "url", "email", "phone"} <= set(rows[0])
    import sqlite3

    assert sqlite3.connect(tmp_path / "out.sqlite").execute("select count(*) from records").fetchone()[0] == 3


def test_pipeline_survives_broken_extractor(tmp_path: Path):
    from modscraper.extractors.base import Extractor

    class Boom(Extractor):
        name = "boom"

        def extract(self, page):
            raise RuntimeError("x")

    spec = JobSpec.model_validate({"urls": ["https://a.at"], "extract": ["emails"]})
    pipe = Pipeline("j", [Boom(), *build_extractors(spec)], [])
    asyncio.run(pipe.process(Page("https://a.at", "a@a.at")))
    assert pipe.stats.extractor_errors == 1 and pipe.stats.records == 1


def test_effective_proxies():
    from modscraper.runner import effective_proxies

    ctx = RunContext(job_id="j", default_proxy_urls=["http://proxy-rotator:8080"])
    base = {"urls": ["https://x.at"], "extract": ["emails"]}
    assert effective_proxies(JobSpec.model_validate(base), ctx) == ["http://proxy-rotator:8080"]
    own = JobSpec.model_validate({**base, "proxy_urls": ["http://p.example.com:1"]})
    assert effective_proxies(own, ctx) == ["http://p.example.com:1"]
    off = JobSpec.model_validate({**base, "use_default_proxy": False})
    assert effective_proxies(off, ctx) == []


class _FakeLocator:
    def __init__(self, page):
        self.page = page
        self.first = self

    async def count(self):
        return 1 if self.page.button_left else 0

    async def is_visible(self):
        return self.page.button_left > 0

    async def scroll_into_view_if_needed(self, timeout=None):
        pass

    async def click(self, timeout=None):
        self.page.button_left -= 1
        self.page.images += 12


class _FakePage:
    def __init__(self, clicks_until_gone):
        self.button_left = clicks_until_gone
        self.images = 12
        self.scrolls = 0

    def locator(self, selector):
        return _FakeLocator(self)

    async def wait_for_timeout(self, ms):
        pass

    async def wait_for_load_state(self, state, timeout=None):
        pass

    async def evaluate(self, js):
        self.scrolls += 1


def test_actions_click_until_button_gone():
    from modscraper.fetchers import run_actions
    from modscraper.schema import PageAction

    page = _FakePage(clicks_until_gone=3)
    acts = [PageAction(type="click", selector=".btn-show-more", repeat=20, wait_ms=0),
            PageAction(type="scroll", repeat=2, wait_ms=0)]
    done = asyncio.run(run_actions(page, acts, "https://x.at"))
    assert done == {"0:click": 3, "1:scroll": 2}
    assert page.images == 48


def test_actions_validation():
    base = {"urls": ["https://x.at"], "extract": ["images"]}
    act = [{"type": "click", "selector": ".more"}]
    JobSpec.model_validate({**base, "fetcher": "browser", "actions": act})
    with pytest.raises(ValidationError):  # needs the browser
        JobSpec.model_validate({**base, "fetcher": "http", "actions": act})
    with pytest.raises(ValidationError):  # click without selector
        JobSpec.model_validate({**base, "fetcher": "browser", "actions": [{"type": "click"}]})


def test_render_export():
    import datetime as dt

    from modscraper.export import render_export

    ts = dt.datetime(2026, 12, 11, 17, 0, tzinfo=dt.timezone.utc)
    rows = [
        {"id": 1, "kind": "emails", "url": "https://a.at/", "scraped_at": ts, "data": {"email": "ä@a.at"}},
        {"id": 2, "kind": "names", "url": "https://a.at/i", "scraped_at": ts, "data": {"name": "Max Muster", "role": None}},
    ]
    out = render_export(rows, "csv").decode("utf-8-sig")
    lines = out.splitlines()
    assert lines[0] == "kind,url,scraped_at,email,name,role"
    assert "ä@a.at" in lines[1] and "2026-12-11T17:00:00+00:00" in lines[1]
    assert len(json.loads(render_export(rows, "json"))) == 2
    assert len(render_export(rows, "jsonl").splitlines()) == 2


def test_needs_browser():
    from modscraper.fetchers import needs_browser

    spa = '<html><body><div id="root"></div><script src="/app.js"></script></body></html>'
    assert needs_browser(Page("https://x.at", spa))
    assert needs_browser(Page("https://x.at", '<body><script>render()</script><p>Laden…</p></body>'))
    assert needs_browser(Page("https://x.at", "<noscript>Bitte JavaScript aktivieren</noscript><p>" + "a " * 100 + "</p>"))
    wordpress = "<body><script>ga()</script><article>" + "Text über die Schule. " * 100 + "</article></body>"
    assert not needs_browser(Page("https://x.at", wordpress))
    assert not needs_browser(Page("https://x.at", "<p>Kurz, aber ohne Script.</p>"))
