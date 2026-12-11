"""Links, page metadata and custom CSS selectors."""

from __future__ import annotations

import json
import re
from typing import Any, Iterable
from urllib.parse import urldefrag, urljoin, urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..page import Page
from ..registry import extractors
from .base import Extractor


def _same_site(a: str, b: str) -> bool:
    def strip(h: str) -> str:
        return h[4:] if h.startswith("www.") else h
    return strip(a) == strip(b)


@extractors.register
class Links(Extractor):
    name = "links"
    description = "Links mit Text, intern/extern markiert; optional per Regex gefiltert"

    class Options(BaseModel):
        model_config = ConfigDict(extra="forbid")
        internal_only: bool = False
        external_only: bool = False
        #: regular expression the absolute URL must match
        pattern: str | None = None

        @field_validator("pattern")
        @classmethod
        def _compiles(cls, v: str | None) -> str | None:
            if v is not None:
                re.compile(v)
            return v

    def extract(self, page: Page) -> Iterable[dict[str, Any]]:
        o = self.options
        rx = re.compile(o.pattern) if o.pattern else None
        for a in page.soup.find_all("a", href=True):
            href, _ = urldefrag(urljoin(page.url, a["href"].strip()))
            if not href.startswith(("http://", "https://")):
                continue
            internal = _same_site((urlsplit(href).hostname or "").lower(), page.host)
            if (o.internal_only and not internal) or (o.external_only and internal):
                continue
            if rx and not rx.search(href):
                continue
            yield {
                "href": href,
                "text": a.get_text(" ", strip=True)[:300] or None,
                "rel": " ".join(a.get("rel", [])) or None,
                "internal": internal,
            }

    def key(self, record: dict[str, Any]) -> str:
        return record["href"]


@extractors.register
class Meta(Extractor):
    name = "meta"
    description = "Titel, Beschreibung, Sprache, Canonical, Open-Graph und JSON-LD-Typen je Seite"

    def extract(self, page: Page) -> Iterable[dict[str, Any]]:
        soup = page.soup

        def meta(**attrs: str) -> str | None:
            el = soup.find("meta", attrs=attrs)
            return el.get("content") if el and el.get("content") else None

        og = {}
        for el in soup.find_all("meta", attrs={"property": re.compile(r"^og:")}):
            if el.get("content"):
                og[el["property"][3:]] = el["content"]
        jsonld_types: list[str] = []
        for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
            try:
                data = json.loads(script.string or "")
            except (ValueError, TypeError):
                continue
            for node in data if isinstance(data, list) else data.get("@graph", [data]) if isinstance(data, dict) else []:
                if isinstance(node, dict) and node.get("@type"):
                    t = node["@type"]
                    jsonld_types.extend(t if isinstance(t, list) else [t])
        canonical = soup.find("link", rel="canonical")
        html = soup.find("html")
        yield {
            "title": soup.title.get_text(strip=True) if soup.title else None,
            "description": meta(name="description"),
            "lang": html.get("lang") if html else None,
            "canonical": urljoin(page.url, canonical["href"]) if canonical and canonical.get("href") else None,
            "og": og or None,
            "jsonld_types": sorted(set(map(str, jsonld_types))) or None,
            "status": page.status,
        }

    def key(self, record: dict[str, Any]) -> str:
        return json.dumps(record, sort_keys=True, default=str)


class CssField(BaseModel):
    model_config = ConfigDict(extra="forbid")
    selector: str
    #: attribute to read; None = text content
    attr: str | None = None
    #: return a list of all matches instead of the first
    multiple: bool = False


@extractors.register
class Css(Extractor):
    name = "css"
    in_all = False
    description = "Eigene Felder per CSS-Selektor, optional ein Datensatz pro Container (item_selector)"

    class Options(BaseModel):
        model_config = ConfigDict(extra="forbid")
        fields: dict[str, CssField | str] = Field(min_length=1)
        #: one record per element matching this selector; None = one record per page
        item_selector: str | None = None
        #: drop records where every field is empty
        skip_empty: bool = True

        @field_validator("fields")
        @classmethod
        def _normalize(cls, v: dict[str, CssField | str]) -> dict[str, CssField | str]:
            return {k: CssField(selector=f) if isinstance(f, str) else f for k, f in v.items()}

    def _value(self, root: Any, f: CssField, base_url: str) -> Any:
        def read(el: Any) -> str | None:
            if f.attr:
                val = el.get(f.attr)
                if isinstance(val, list):
                    val = " ".join(val)
                if val and f.attr in ("href", "src"):
                    val = urljoin(base_url, val)
                return val
            return el.get_text(" ", strip=True) or None

        if f.multiple:
            return [v for v in (read(el) for el in root.select(f.selector)) if v]
        el = root.select_one(f.selector)
        return read(el) if el is not None else None

    def extract(self, page: Page) -> Iterable[dict[str, Any]]:
        o = self.options
        roots = page.soup.select(o.item_selector) if o.item_selector else [page.soup]
        for root in roots:
            rec = {name: self._value(root, f, page.url) for name, f in o.fields.items()}  # type: ignore[arg-type]
            if o.skip_empty and not any(rec.values()):
                continue
            yield rec

    def key(self, record: dict[str, Any]) -> str:
        return json.dumps(record, sort_keys=True, default=str)
