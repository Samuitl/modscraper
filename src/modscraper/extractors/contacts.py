"""E-mail addresses and phone numbers."""

from __future__ import annotations

import re
from typing import Any, Iterable
from urllib.parse import unquote

from pydantic import BaseModel, ConfigDict

from ..page import Page
from ..registry import extractors
from .base import Extractor

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,24}")

# "max [at] firma [dot] at", "max(at)firma.at", "max {at} firma.at"
_AT = re.compile(r"\s*[\[\(\{]\s*(?:at|@|ät)\s*[\]\)\}]\s*", re.I)
_DOT = re.compile(r"\s*[\[\(\{]\s*(?:dot|punkt|\.)\s*[\]\)\}]\s*", re.I)

# file names that look like addresses, e.g. logo@2x.png
_FILE_TLDS = {"png", "jpg", "jpeg", "gif", "webp", "svg", "avif", "css", "js", "ico", "bmp", "tif", "tiff"}
_DEFAULT_IGNORED_DOMAINS = [
    "example.com", "example.org", "example.net", "domain.com", "email.com",
    "sentry.io", "sentry.wixpress.com", "wixpress.com", "sentry-next.wixpress.com",
]


def decode_cfemail(hexstr: str) -> str | None:
    """Decode Cloudflare's e-mail obfuscation (``data-cfemail``)."""
    try:
        data = bytes.fromhex(hexstr)
    except ValueError:
        return None
    if len(data) < 2:
        return None
    key = data[0]
    try:
        return bytes(b ^ key for b in data[1:]).decode("utf-8")
    except UnicodeDecodeError:
        return None


def deobfuscate(text: str) -> str:
    return _DOT.sub(".", _AT.sub("@", text))


@extractors.register
class Emails(Extractor):
    name = "emails"
    description = "E-Mail-Adressen (mailto, Text, einfache Verschleierung, Cloudflare)"

    class Options(BaseModel):
        model_config = ConfigDict(extra="forbid")
        deobfuscate: bool = True
        ignore_domains: list[str] = list(_DEFAULT_IGNORED_DOMAINS)
        #: only keep addresses whose domain matches the page host (or a subdomain)
        same_domain_only: bool = False

    def _valid(self, email: str, page: Page) -> bool:
        local, _, domain = email.rpartition("@")
        if not local or not domain:
            return False
        tld = domain.rsplit(".", 1)[-1]
        if tld in _FILE_TLDS:
            return False
        if any(domain == d or domain.endswith("." + d) for d in self.options.ignore_domains):
            return False
        if self.options.same_domain_only:
            host = page.host.removeprefix("www.")
            if not (domain == host or domain.endswith("." + host) or host.endswith("." + domain)):
                return False
        return True

    def extract(self, page: Page) -> Iterable[dict[str, Any]]:
        found: dict[str, str] = {}

        def add(raw: str, source: str) -> None:
            email = raw.strip().strip(".").lower()
            if EMAIL_RE.fullmatch(email) and self._valid(email, page):
                found.setdefault(email, source)

        soup = page.soup
        for a in soup.select('a[href^="mailto:" i]'):
            addr = unquote(a["href"].split(":", 1)[1].split("?", 1)[0])
            for part in addr.split(","):
                add(part, "mailto")

        for el in soup.select("[data-cfemail]"):
            decoded = decode_cfemail(el["data-cfemail"])
            if decoded:
                add(decoded, "cloudflare")
        for a in soup.select('a[href*="/cdn-cgi/l/email-protection#"]'):
            decoded = decode_cfemail(a["href"].rsplit("#", 1)[-1])
            if decoded:
                add(decoded, "cloudflare")

        text = page.text
        if self.options.deobfuscate:
            text = deobfuscate(text)
        for m in EMAIL_RE.finditer(text):
            add(m.group(0), "text")

        for email, source in found.items():
            yield {"email": email, "source": source}

    def key(self, record: dict[str, Any]) -> str:
        return record["email"]


# --- phones --------------------------------------------------------------------

_PHONE_LABEL_RE = re.compile(
    r"(?:tel(?:efon)?|phone|fon|mobil(?:e)?|handy|fax)\.?\s*(?:nr\.?)?\s*[:\-]?\s*"
    r"((?:\+|00)?\(?\d[\d \t/().\-]{5,}\d)",
    re.I,
)
_PHONE_INTL_RE = re.compile(r"(?<![\w+])((?:\+|00)[1-9][\d \t/().\-]{6,}\d)")


def normalize_phone(raw: str) -> str | None:
    # "+43 (0) 1 234" -> the bracketed trunk zero is not dialled internationally
    s = re.sub(r"\(\s*0\s*\)", "", raw.strip())
    plus = s.startswith("+") or s.startswith("00")
    digits = re.sub(r"\D", "", s)
    if s.startswith("00"):
        digits = digits[2:]
    if not 7 <= len(digits) <= 15:
        return None
    return ("+" if plus else "") + digits


@extractors.register
class Phones(Extractor):
    name = "phones"
    description = "Telefonnummern (tel:-Links, beschriftete und internationale Nummern)"

    class Options(BaseModel):
        model_config = ConfigDict(extra="forbid")
        include_fax: bool = False

    def extract(self, page: Page) -> Iterable[dict[str, Any]]:
        found: dict[str, dict[str, Any]] = {}

        def add(raw: str, source: str, label: str | None = None) -> None:
            norm = normalize_phone(raw)
            if norm and norm not in found:
                found[norm] = {"phone": norm, "raw": raw.strip(), "source": source, "label": label}

        for a in page.soup.select('a[href^="tel:" i]'):
            add(unquote(a["href"].split(":", 1)[1]), "tel")

        fax: set[str] = set()
        for m in _PHONE_LABEL_RE.finditer(page.text):
            label = m.group(0)[: m.start(1) - m.start(0)].strip(" :-.").lower()
            if label.startswith("fax") and not self.options.include_fax:
                norm = normalize_phone(m.group(1))
                if norm:
                    fax.add(norm)
                continue
            add(m.group(1), "label", label)
        for m in _PHONE_INTL_RE.finditer(page.text):
            if normalize_phone(m.group(1)) not in fax:
                add(m.group(1), "text")

        yield from found.values()

    def key(self, record: dict[str, Any]) -> str:
        return record["phone"]
