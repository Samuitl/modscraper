"""File based exporters: jsonl, json, csv, sqlite and stdout."""

from __future__ import annotations

import asyncio
import csv
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, TextIO

from pydantic import BaseModel, ConfigDict

from ..records import Record
from ..registry import exporters
from .base import Exporter, RunContext, UnsafeOutput


class FileOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    #: file path; "{job_id}" is replaced. Relative paths are resolved against OUTPUT_DIR.
    path: str = "{job_id}.out"
    #: only write records of these kinds (extractor names); empty = all
    kinds: list[str] = []


def resolve_path(template: str, ctx: RunContext) -> Path:
    raw = template.replace("{job_id}", ctx.job_id)
    p = Path(raw)
    if not ctx.trusted:
        if p.is_absolute():
            raise UnsafeOutput(f"absolute output paths are not allowed via the API: {raw}")
        base = ctx.output_dir.resolve()
        full = (base / p).resolve()
        if base != full and base not in full.parents:
            raise UnsafeOutput(f"output path escapes OUTPUT_DIR: {raw}")
        return full
    return p if p.is_absolute() else ctx.output_dir / p


class _FileExporter(Exporter):
    shorthand_field = "path"
    Options = FileOptions
    default_suffix = ".out"

    @classmethod
    def check(cls, options: BaseModel, ctx: RunContext) -> None:
        resolve_path(options.path, ctx)  # type: ignore[attr-defined]

    def __init__(self, options: BaseModel, ctx: RunContext) -> None:
        super().__init__(options, ctx)
        path = options.path  # type: ignore[attr-defined]
        if path == "{job_id}.out":
            path = "{job_id}" + self.default_suffix
        self.path = resolve_path(path, ctx)
        self.kinds = set(options.kinds)  # type: ignore[attr-defined]
        self.count = 0

    def _keep(self, records: list[Record]) -> list[Record]:
        return [r for r in records if not self.kinds or r.kind in self.kinds]

    def describe(self) -> dict[str, Any]:
        return {"type": self.name, "path": str(self.path), "records": self.count}


@exporters.register
class JsonLines(_FileExporter):
    name = "jsonl"
    default_suffix = ".jsonl"
    description = "Eine JSON-Zeile pro Datensatz (streamend, gut für große Jobs)"

    async def open(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh: TextIO = self.path.open("w", encoding="utf-8")

    async def write(self, records: list[Record]) -> None:
        for r in self._keep(records):
            self._fh.write(json.dumps(r.to_dict(), ensure_ascii=False, default=str) + "\n")
            self.count += 1
        self._fh.flush()

    async def close(self, failed: bool = False) -> None:
        if getattr(self, "_fh", None):
            self._fh.close()


@exporters.register
class Json(_FileExporter):
    name = "json"
    default_suffix = ".json"
    description = "JSON-Array aller Datensätze"

    async def open(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh: TextIO = self.path.open("w", encoding="utf-8")
        self._fh.write("[\n")

    async def write(self, records: list[Record]) -> None:
        for r in self._keep(records):
            if self.count:
                self._fh.write(",\n")
            self._fh.write(json.dumps(r.to_dict(), ensure_ascii=False, default=str))
            self.count += 1

    async def close(self, failed: bool = False) -> None:
        if getattr(self, "_fh", None):
            self._fh.write("\n]\n")
            self._fh.close()


def _flat(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, default=str)
    return value


@exporters.register
class Csv(_FileExporter):
    name = "csv"
    default_suffix = ".csv"
    description = "CSV mit Spalten kind, url, scraped_at + allen Datenfeldern (wird am Ende geschrieben)"

    async def open(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._rows: list[dict[str, Any]] = []
        self._cols: dict[str, None] = {}

    async def write(self, records: list[Record]) -> None:
        for r in self._keep(records):
            row = {"kind": r.kind, "url": r.url, "scraped_at": r.scraped_at}
            for k, v in r.data.items():
                row[k] = _flat(v)
                self._cols.setdefault(k, None)
            self._rows.append(row)
            self.count += 1

    async def close(self, failed: bool = False) -> None:
        cols = ["kind", "url", "scraped_at", *self._cols]

        def dump() -> None:
            with self.path.open("w", encoding="utf-8-sig", newline="") as fh:  # BOM: Excel-friendly
                w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
                w.writeheader()
                w.writerows(self._rows)

        await asyncio.to_thread(dump)


@exporters.register
class Sqlite(_FileExporter):
    name = "sqlite"
    default_suffix = ".sqlite"
    description = "SQLite-Datei, Tabelle 'records' (job_id, kind, url, data als JSON)"

    async def open(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(self.path)
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS records (id INTEGER PRIMARY KEY, job_id TEXT, kind TEXT, "
            "url TEXT, data TEXT, scraped_at TEXT)"
        )
        self._db.commit()

    async def write(self, records: list[Record]) -> None:
        rows = [
            (r.job_id, r.kind, r.url, json.dumps(r.data, ensure_ascii=False, default=str), r.scraped_at)
            for r in self._keep(records)
        ]
        self._db.executemany("INSERT INTO records (job_id, kind, url, data, scraped_at) VALUES (?,?,?,?,?)", rows)
        self._db.commit()
        self.count += len(rows)

    async def close(self, failed: bool = False) -> None:
        if getattr(self, "_db", None):
            self._db.close()


class StdoutOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kinds: list[str] = []


@exporters.register
class Stdout(Exporter):
    name = "stdout"
    Options = StdoutOptions
    description = "JSON-Zeilen auf die Standardausgabe (praktisch in der CLI)"

    async def write(self, records: list[Record]) -> None:
        kinds = set(self.options.kinds)  # type: ignore[attr-defined]
        for r in records:
            if not kinds or r.kind in kinds:
                sys.stdout.write(json.dumps(r.to_dict(), ensure_ascii=False, default=str) + "\n")
        sys.stdout.flush()
