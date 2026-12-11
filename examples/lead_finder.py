#!/usr/bin/env python3
"""Lead finder: a small discovery script that only talks to the modscraper API.

1. Find company websites: either from a file of URLs/domains (--domains) or by
   scraping one or more directory/listing pages for outgoing links (--directory-url).
2. Send one job per batch of websites that visits the start page plus its
   Impressum/Kontakt/Team pages and extracts e-mails, phones and names.
3. Wait, collect the results and write one row per website to a CSV file.

No dependencies beyond the Python standard library.

    python lead_finder.py --domains firmen.txt --out leads.csv
    python lead_finder.py --directory-url "https://verzeichnis.example/tischler-wien" \
        --link-pattern "^https?://(?!verzeichnis\\.example)" --out leads.csv

Legal note: collecting contact data of people is processing of personal data
(GDPR). Sending advertising e-mails to them usually requires prior consent
(in Austria: § 174 TKG 2021). Check this before using the results.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
import urllib.error
import urllib.request
from collections import defaultdict
from urllib.parse import urlsplit

SKIP_HOSTS = (
    "facebook.com", "instagram.com", "linkedin.com", "xing.com", "twitter.com", "x.com", "youtube.com",
    "tiktok.com", "google.com", "goo.gl", "apple.com", "wikipedia.org", "pinterest.com", "whatsapp.com",
    "maps.app.goo.gl", "openstreetmap.org", "herold.at", "wko.at", "firmenabc.at",
)
CONTACT_PAGES = r"re:(?i)(impressum|imprint|kontakt|contact|about|ueber-uns|uber-uns|team|unternehmen)"


class Api:
    def __init__(self, base: str, key: str | None) -> None:
        self.base = base.rstrip("/")
        self.key = key

    def _call(self, method: str, path: str, body: dict | None = None) -> dict:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("content-type", "application/json")
        if self.key:
            req.add_header("x-api-key", self.key)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as e:
            raise SystemExit(f"API {method} {path} -> {e.code}: {e.read().decode(errors='replace')}") from None

    def submit(self, spec: dict) -> str:
        return self._call("POST", "/jobs", spec)["id"]

    def wait(self, job_id: str, poll: float) -> dict:
        while True:
            job = self._call("GET", f"/jobs/{job_id}")
            if job["status"] in ("done", "partial", "failed", "cancelled"):
                return job
            print(f"  job {job_id[:8]}: {job['status']} ({job.get('result_count', 0)} results so far)", file=sys.stderr)
            time.sleep(poll)

    def results(self, job_id: str, kind: str | None = None) -> list[dict]:
        out, after = [], 0
        while True:
            q = f"/jobs/{job_id}/results?limit=5000&after_id={after}" + (f"&kind={kind}" if kind else "")
            page = self._call("GET", q)
            out.extend(page["results"])
            if page["next_after_id"] is None:
                return out
            after = page["next_after_id"]


def site_of(url: str) -> str:
    host = (urlsplit(url if "://" in url else "https://" + url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def skip(host: str) -> bool:
    return not host or any(host == h or host.endswith("." + h) for h in SKIP_HOSTS)


def discover(api: Api, args: argparse.Namespace) -> list[str]:
    sites: dict[str, str] = {}
    if args.domains:
        with open(args.domains, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line and not line.startswith("#"):
                    url = line if "://" in line else "https://" + line
                    sites.setdefault(site_of(url), url)
    if args.directory_url:
        print(f"[1] scanning {len(args.directory_url)} directory page(s) for company links", file=sys.stderr)
        links_opts: dict = {"external_only": True}
        if args.link_pattern:
            links_opts["pattern"] = args.link_pattern
        spec = {
            "urls": args.directory_url,
            "fetcher": args.fetcher,
            "crawl": {"max_depth": args.directory_depth, "max_pages": args.directory_max_pages,
                      "strategy": "same-hostname"},
            "extract": [{"name": "links", "options": links_opts}],
            "tags": {"step": "discovery"},
        }
        if args.directory_follow:
            spec["crawl"]["include"] = [args.directory_follow]
        job_id = api.submit(spec)
        job = api.wait(job_id, args.poll)
        if job["status"] == "failed":
            raise SystemExit(f"discovery job failed: {job.get('error')}")
        for r in api.results(job_id, "links"):
            href = r["data"]["href"]
            host = site_of(href)
            if not skip(host):
                parts = urlsplit(href)
                sites.setdefault(host, f"{parts.scheme}://{parts.netloc}/")
    urls = list(sites.values())[: args.limit]
    print(f"    {len(urls)} websites to visit", file=sys.stderr)
    return urls


def scrape(api: Api, urls: list[str], args: argparse.Namespace) -> list[dict]:
    jobs = []
    for i in range(0, len(urls), args.batch):
        chunk = urls[i : i + args.batch]
        spec = {
            "urls": chunk,
            "fetcher": args.fetcher,
            "crawl": {
                "max_depth": 1,
                "max_pages": len(chunk) * args.pages_per_site,
                "strategy": "same-domain",
                "include": [CONTACT_PAGES],
            },
            "extract": ["emails", "phones", "names"],
            "tags": {"step": "contacts"},
        }
        jobs.append(api.submit(spec))
    print(f"[2] {len(jobs)} contact job(s) submitted", file=sys.stderr)
    records = []
    for job_id in jobs:
        job = api.wait(job_id, args.poll)
        if job["status"] == "failed":
            print(f"    job {job_id} failed: {job.get('error')}", file=sys.stderr)
            continue
        records.extend(api.results(job_id))
    return records


def write_csv(urls: list[str], records: list[dict], path: str) -> int:
    by_site: dict[str, dict] = defaultdict(lambda: {"emails": {}, "phones": {}, "names": {}, "pages": set()})
    for r in records:
        s = by_site[site_of(r["url"])]
        s["pages"].add(r["url"])
        d = r["data"]
        if r["kind"] == "emails":
            s["emails"][d["email"]] = None
        elif r["kind"] == "phones":
            s["phones"][d["phone"]] = None
        elif r["kind"] == "names":
            s["names"][d["name"] + (f" ({d['role']})" if d.get("role") else "")] = None
    rows = 0
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["website", "emails", "phones", "names", "pages"])
        for url in urls:
            s = by_site.get(site_of(url))
            if not s:
                continue
            w.writerow([url, "; ".join(s["emails"]), "; ".join(s["phones"]), "; ".join(s["names"]),
                        " ".join(sorted(s["pages"]))])
            rows += 1
    return rows


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--api", default=os.environ.get("SCRAPER_API", "http://localhost:8000"))
    p.add_argument("--api-key", default=os.environ.get("SCRAPER_API_KEY"))
    p.add_argument("--domains", help="text file, one URL or domain per line")
    p.add_argument("--directory-url", action="append", help="listing page with links to company websites")
    p.add_argument("--link-pattern", help="regex an outgoing link must match to count as a company website")
    p.add_argument("--directory-depth", type=int, default=0, help="follow pagination of the listing (with --directory-follow)")
    p.add_argument("--directory-follow", help='which listing pages to follow, e.g. "re:[?&]page=\\d+"')
    p.add_argument("--directory-max-pages", type=int, default=20)
    p.add_argument("--fetcher", choices=["http", "browser", "auto"], default="auto")
    p.add_argument("--pages-per-site", type=int, default=6)
    p.add_argument("--batch", type=int, default=25, help="websites per job")
    p.add_argument("--limit", type=int, default=500, help="max websites")
    p.add_argument("--poll", type=float, default=5)
    p.add_argument("--out", default="leads.csv")
    args = p.parse_args()
    if not args.domains and not args.directory_url:
        p.error("give --domains and/or --directory-url")

    api = Api(args.api, args.api_key)
    urls = discover(api, args)
    if not urls:
        print("no websites found", file=sys.stderr)
        return 1
    records = scrape(api, urls, args)
    rows = write_csv(urls, records, args.out)
    print(f"[3] {rows} websites with results written to {args.out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
