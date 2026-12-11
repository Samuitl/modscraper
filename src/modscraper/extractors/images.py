from __future__ import annotations

from typing import Any, Iterable
from urllib.parse import urljoin

from pydantic import BaseModel, ConfigDict

from ..page import Page
from ..registry import extractors
from .base import Extractor

LAZY_ATTRS = ("src", "data-src", "data-lazy-src", "data-original", "data-lazy")


def _srcset_urls(value: str) -> list[str]:
    urls = []
    for part in value.split(","):
        bits = part.strip().split()
        if bits:
            urls.append(bits[0])
    return urls


def _int(value: Any) -> int | None:
    try:
        return int(str(value).strip().rstrip("px"))
    except (TypeError, ValueError):
        return None


@extractors.register
class Images(Extractor):
    name = "images"
    description = "Bilder aus <img>, srcset, <picture> und og:image"

    class Options(BaseModel):
        model_config = ConfigDict(extra="forbid")
        include_srcset: bool = True
        include_og: bool = True
        include_svg: bool = True
        include_data_uri: bool = False
        #: skip images whose width/height attribute is known and smaller
        min_size: int = 0

    def extract(self, page: Page) -> Iterable[dict[str, Any]]:
        o = self.options
        soup = page.soup

        def make(src: str, origin: str, alt: str | None = None, w=None, h=None):
            src = src.strip()
            if not src:
                return None
            if src.startswith("data:"):
                if not o.include_data_uri:
                    return None
            else:
                src = urljoin(page.url, src)
                if not src.startswith(("http://", "https://")):
                    return None
            if not o.include_svg and src.lower().split("?")[0].endswith(".svg"):
                return None
            if o.min_size and ((w is not None and w < o.min_size) or (h is not None and h < o.min_size)):
                return None
            return {"src": src, "alt": alt or None, "width": w, "height": h, "origin": origin}

        for img in soup.find_all("img"):
            alt = img.get("alt")
            w, h = _int(img.get("width")), _int(img.get("height"))
            for attr in LAZY_ATTRS:
                if img.get(attr):
                    rec = make(img[attr], "img", alt, w, h)
                    if rec:
                        yield rec
                    break
            if o.include_srcset:
                for attr in ("srcset", "data-srcset"):
                    if img.get(attr):
                        for u in _srcset_urls(img[attr]):
                            rec = make(u, "srcset", alt, w, h)
                            if rec:
                                yield rec

        if o.include_srcset:
            for source in soup.select("picture source[srcset]"):
                for u in _srcset_urls(source["srcset"]):
                    rec = make(u, "picture")
                    if rec:
                        yield rec

        if o.include_og:
            for meta in soup.find_all("meta", attrs={"property": ["og:image", "og:image:url"]}):
                rec = make(meta.get("content", ""), "og")
                if rec:
                    yield rec

    def key(self, record: dict[str, Any]) -> str:
        return record["src"]
