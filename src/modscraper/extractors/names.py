"""Person names - heuristic.

Sources, from most to least reliable:

1. schema.org ``Person`` in JSON-LD and microdata
2. ``<meta name="author">``
3. Role labels in the visible text, typical for Impressum/Kontakt/Team pages:
   ``Geschäftsführer: Mag. Anna Muster``, ``Inhaber: Max Mustermann``

Name recognition without a language model is never perfect. For better
recall write an extra plugin (e.g. with spaCy NER) and register it under a
new name; the rest of the system does not change.
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterable

from pydantic import BaseModel, ConfigDict

from ..page import Page
from ..registry import extractors
from .base import Extractor

ROLES = [
    "Geschäftsführerin", "Geschäftsführer", "Geschäftsführung", "Inhaberin", "Inhaber",
    "Ansprechpartnerin", "Ansprechpartner", "Kontaktperson", "Vertreten durch",
    "Vertretungsberechtigte", "Vertretungsberechtigter", "Vorstand", "Gründerin", "Gründer",
    "Leitung", "Prokurist", "Prokuristin", "Redaktion", "Verantwortlich",
    "CEO", "CTO", "COO", "CFO", "Managing Director", "Owner", "Founder", "Co-Founder",
    "Contact person", "Director",
]
_TITLE = r"(?:(?:Dr|Mag|Prof|Ing|DI|Dipl\.-Ing|Dipl\.-Kfm|MMag|Dkfm|Mr|Mrs|Ms|Frau|Herr)\.?(?:\s*\(FH\))?\s+)"
_WORD = r"[A-ZÄÖÜ][a-zäöüßéèáàóòúùçñ'\-]+"
NAME_RE = re.compile(rf"(?P<name>{_TITLE}*{_WORD}(?:\s+(?:von|van|de|der|zu)?\s*{_WORD}){{1,2}})")
ROLE_RE = re.compile(
    r"(?P<role>" + "|".join(re.escape(r) for r in sorted(ROLES, key=len, reverse=True)) + r")"
    r"(?:\(in\)|/in|:in|\*in)?\s*[:\-–]?\s*",
)
_POST_NOMINALS = re.compile(r",?\s*(?:MBA|MSc|BSc|BA|MA|LL\.?M\.?|PhD)\b\.?")
# words that start with a capital but are not part of a person's name
STOP = {
    "gmbh", "kg", "og", "ag", "eu", "e.u.", "co", "mbh", "straße", "strasse", "gasse", "platz", "weg",
    "wien", "graz", "linz", "salzburg", "innsbruck", "österreich", "austria", "deutschland",
    "telefon", "tel", "fax", "email", "e-mail", "mail", "kontakt", "impressum", "firmenbuch",
    "firmenbuchnummer", "firmenbuchgericht", "uid", "atu", "handelsgericht", "landesgericht",
    "unternehmensgegenstand", "sitz", "web", "internet", "homepage", "adresse", "anschrift",
    "team", "office", "service", "support", "information", "informationen", "datenschutz",
}


def _clean(name: str) -> str:
    name = _POST_NOMINALS.sub("", name)
    return re.sub(r"\s+", " ", name).strip(" ,;.-")


def _plausible(name: str) -> bool:
    parts = [p for p in re.split(r"\s+", name) if p]
    plain = [p for p in parts if not p.endswith(".") and p not in {"von", "van", "de", "der", "zu", "Frau", "Herr"}]
    if len(plain) < 2:
        return False
    return not any(p.lower().strip(".") in STOP for p in parts)


def _jsonld_persons(node: Any, out: list[tuple[str, str | None]]) -> None:
    if isinstance(node, list):
        for n in node:
            _jsonld_persons(n, out)
        return
    if not isinstance(node, dict):
        return
    types = node.get("@type")
    types = types if isinstance(types, list) else [types]
    if "Person" in types and isinstance(node.get("name"), str):
        out.append((node["name"], node.get("jobTitle") if isinstance(node.get("jobTitle"), str) else None))
    for value in node.values():
        if isinstance(value, (dict, list)):
            _jsonld_persons(value, out)


@extractors.register
class Names(Extractor):
    name = "names"
    description = "Personennamen (schema.org, author-Meta, Rollen wie Geschäftsführer/Inhaber) - Heuristik"

    class Options(BaseModel):
        model_config = ConfigDict(extra="forbid")
        use_structured_data: bool = True
        use_role_labels: bool = True
        use_author_meta: bool = True
        extra_roles: list[str] = []

    def extract(self, page: Page) -> Iterable[dict[str, Any]]:
        o = self.options
        seen: dict[str, dict[str, Any]] = {}

        def add(name: str, role: str | None, source: str) -> None:
            name = _clean(name)
            if not _plausible(name):
                return
            k = name.lower()
            if k not in seen:
                seen[k] = {"name": name, "role": role, "source": source}
            elif role and not seen[k]["role"]:
                seen[k]["role"] = role

        soup = page.soup
        if o.use_structured_data:
            for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
                try:
                    data = json.loads(script.string or "")
                except (ValueError, TypeError):
                    continue
                persons: list[tuple[str, str | None]] = []
                _jsonld_persons(data, persons)
                for name, role in persons:
                    add(name, role, "json-ld")
            for el in soup.select('[itemtype*="schema.org/Person"]'):
                n = el.select_one('[itemprop="name"]')
                r = el.select_one('[itemprop="jobTitle"]')
                if n:
                    add(n.get_text(" ", strip=True), r.get_text(" ", strip=True) if r else None, "microdata")

        if o.use_author_meta:
            meta = soup.find("meta", attrs={"name": "author"})
            if meta and meta.get("content"):
                add(meta["content"], "author", "meta")

        if o.use_role_labels:
            role_re = ROLE_RE
            if o.extra_roles:
                roles = ROLES + o.extra_roles
                role_re = re.compile(
                    r"(?P<role>" + "|".join(re.escape(r) for r in sorted(roles, key=len, reverse=True)) + r")"
                    r"(?:\(in\)|/in|:in|\*in)?\s*[:\-–]?\s*"
                )
            lines = page.text.splitlines()
            for i, line in enumerate(lines):
                for m in role_re.finditer(line):
                    rest = line[m.end():]
                    # "Geschäftsführer:" with the name on the next line
                    if not rest.strip() and i + 1 < len(lines):
                        rest = lines[i + 1]
                    # several names: "Max Muster, Anna Beispiel und Eva Test"
                    for chunk in re.split(r",|;|\bund\b|\band\b|&", rest)[:4]:
                        nm = NAME_RE.match(chunk.strip())
                        if nm:
                            add(nm.group("name"), m.group("role"), "role-label")

        yield from seen.values()

    def key(self, record: dict[str, Any]) -> str:
        return record["name"].lower()
