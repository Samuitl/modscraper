"""The fetched page handed to every extractor."""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import cached_property
from typing import Any
from urllib.parse import urlsplit

from bs4 import BeautifulSoup


@dataclass
class Page:
    url: str
    html: str
    status: int | None = None
    depth: int = 0
    meta: dict[str, Any] = field(default_factory=dict)

    @cached_property
    def soup(self) -> BeautifulSoup:
        try:
            return BeautifulSoup(self.html, "lxml")
        except Exception:  # lxml missing or broken markup
            return BeautifulSoup(self.html, "html.parser")

    @cached_property
    def text(self) -> str:
        """Visible text, one block per line (scripts and styles removed)."""
        soup = BeautifulSoup(self.html, "lxml") if self.html else BeautifulSoup("", "html.parser")
        for tag in soup(["script", "style", "noscript", "template"]):
            tag.decompose()
        lines = (ln.strip() for ln in soup.get_text("\n").splitlines())
        return "\n".join(ln for ln in lines if ln)

    @cached_property
    def host(self) -> str:
        return (urlsplit(self.url).hostname or "").lower()
