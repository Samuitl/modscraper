"""Command line interface.

    modscraper run job.json                      run a job file locally (no database needed)
    modscraper run --url https://example.com --extract emails,phones --output csv:out.csv
    modscraper api [--host 0.0.0.0 --port 8000]   start the REST API
    modscraper worker                            start a worker (needs DATABASE_URL)
    modscraper plugins                           list extractors and exporters
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import uuid
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from .config import Settings


def _setup_logging(level: str) -> None:
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    # Crawlee is chatty on INFO
    logging.getLogger("crawlee").setLevel(logging.WARNING if level == "INFO" else level)
    logging.getLogger("httpx").setLevel(logging.WARNING)


def _spec_from_args(args: argparse.Namespace) -> dict[str, Any]:
    if args.job:
        raw = sys.stdin.read() if args.job == "-" else Path(args.job).read_text(encoding="utf-8")
        spec: dict[str, Any] = json.loads(raw)
    else:
        spec = {}
    if args.url:
        spec["urls"] = args.url
    if args.fetcher:
        spec["fetcher"] = args.fetcher
    if args.extract:
        spec["extract"] = [e.strip() for e in args.extract.split(",") if e.strip()]
    if args.output:
        spec["output"] = args.output
    crawl = spec.setdefault("crawl", {})
    if args.depth is not None:
        crawl["max_depth"] = args.depth
    if args.max_pages is not None:
        crawl["max_pages"] = args.max_pages
    if args.no_robots:
        crawl["respect_robots_txt"] = False
    if args.proxy:
        spec["proxy_urls"] = args.proxy
    if args.no_proxy:
        spec["use_default_proxy"] = False
    if not spec.get("output"):
        spec["output"] = ["stdout"]
    return spec


def cmd_run(args: argparse.Namespace, settings: Settings) -> int:
    from .exporters.base import RunContext
    from .registry import load_plugins
    from .runner import run_job
    from .schema import JobSpec

    load_plugins()
    try:
        spec = JobSpec.model_validate(_spec_from_args(args))
    except ValidationError as e:
        print(f"invalid job spec:\n{e}", file=sys.stderr)
        return 2
    job_id = args.job_id or uuid.uuid4().hex[:12]
    ctx = RunContext(job_id=job_id, output_dir=Path(args.output_dir), trusted=True,
                     database_url=settings.database_url, default_proxy_urls=settings.proxy_urls,
                     tags=spec.tags)
    stats = asyncio.run(run_job(spec, ctx))
    print(json.dumps({"job_id": job_id, **stats}, indent=2, ensure_ascii=False), file=sys.stderr)
    return 0


def cmd_api(args: argparse.Namespace, settings: Settings) -> int:
    import uvicorn

    # keep idle connections open longer than typical client poll intervals (default is 5 s:
    # a client polling every 5 s would hit the server closing the connection)
    uvicorn.run("modscraper.api:app", host=args.host, port=args.port, log_level=settings.log_level.lower(),
                proxy_headers=True, timeout_keep_alive=75)
    return 0


def cmd_worker(args: argparse.Namespace, settings: Settings) -> int:
    from .worker import main_async

    asyncio.run(main_async(settings))
    return 0


def cmd_plugins(args: argparse.Namespace, settings: Settings) -> int:
    from .registry import exporters, extractors, load_plugins

    load_plugins()
    print("Extractors:")
    for n, c in extractors.items():
        print(f"  {n:<10} {'' if c.in_all else '(nicht in all) '}{c.description}")
    print("Exporters:")
    for n, c in exporters.items():
        sh = f"  [{n}:<{c.shorthand_field}>]" if c.shorthand_field else ""
        print(f"  {n:<10} {c.description}{sh}")
    return 0


def main(argv: list[str] | None = None) -> int:
    settings = Settings.from_env()
    p = argparse.ArgumentParser(prog="modscraper", description="Modular web scraper")
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="run a job locally")
    r.add_argument("job", nargs="?", help="job spec JSON file ('-' = stdin); flags override it")
    r.add_argument("--url", action="append", help="start URL (repeatable)")
    r.add_argument("--fetcher", choices=["http", "browser", "auto"])
    r.add_argument("--extract", help="comma separated, e.g. emails,phones,names or all")
    r.add_argument("--output", action="append", help="e.g. json:out.json, csv:out.csv, postgres:table, stdout")
    r.add_argument("--depth", type=int, help="link depth to follow (0 = only start URLs)")
    r.add_argument("--max-pages", type=int)
    r.add_argument("--no-robots", action="store_true", help="ignore robots.txt (only for your own sites)")
    r.add_argument("--proxy", action="append", help="proxy URL for this run (repeatable); overrides PROXY_URLS")
    r.add_argument("--no-proxy", action="store_true", help="do not use PROXY_URLS")
    r.add_argument("--output-dir", default=str(settings.output_dir), help="base for relative output paths")
    r.add_argument("--job-id")
    r.set_defaults(func=cmd_run)

    a = sub.add_parser("api", help="start the REST API")
    a.add_argument("--host", default="127.0.0.1")
    a.add_argument("--port", type=int, default=8000)
    a.set_defaults(func=cmd_api)

    w = sub.add_parser("worker", help="start a queue worker")
    w.set_defaults(func=cmd_worker)

    pl = sub.add_parser("plugins", help="list plugins")
    pl.set_defaults(func=cmd_plugins)

    args = p.parse_args(argv)
    _setup_logging(settings.log_level)
    return args.func(args, settings)


if __name__ == "__main__":
    raise SystemExit(main())
