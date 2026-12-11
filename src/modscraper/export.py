"""Turn stored results into a downloadable file."""

from __future__ import annotations

from typing import Any


def render_export(rows: list[dict[str, Any]], fmt: str) -> bytes:
    """Rows from the results table -> file content (csv/jsonl/json)."""
    import csv
    import io
    import json

    def plain(r: dict[str, Any]) -> dict[str, Any]:
        ts = r.get("scraped_at")
        return {"kind": r["kind"], "url": r["url"],
                "scraped_at": ts.isoformat() if hasattr(ts, "isoformat") else ts, "data": r["data"]}

    if fmt == "jsonl":
        return "".join(json.dumps(plain(r), ensure_ascii=False, default=str) + "\n" for r in rows).encode()
    if fmt == "json":
        return json.dumps([plain(r) for r in rows], ensure_ascii=False, default=str, indent=1).encode()
    cols: dict[str, None] = {}
    for r in rows:
        for k in r["data"]:
            cols.setdefault(k, None)
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=["kind", "url", "scraped_at", *cols], extrasaction="ignore")
    w.writeheader()
    for r in rows:
        p = plain(r)
        line = {"kind": p["kind"], "url": p["url"], "scraped_at": p["scraped_at"]}
        for k, v in r["data"].items():
            line[k] = json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v
        w.writerow(line)
    return ("﻿" + buf.getvalue()).encode("utf-8")  # BOM: Excel opens umlauts correctly
