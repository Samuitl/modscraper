"""Extractor plugin interface.

An extractor turns one :class:`~modscraper.page.Page` into zero or more plain
``dict`` records. It must not do I/O; it runs in a worker thread.

Minimal plugin::

    from pydantic import BaseModel
    from modscraper.extractors.base import Extractor
    from modscraper.registry import extractors

    @extractors.register
    class Prices(Extractor):
        name = "prices"
        in_all = False

        class Options(BaseModel):
            currency: str = "EUR"

        def extract(self, page):
            for el in page.soup.select("[itemprop=price]"):
                yield {"price": el.get("content") or el.get_text(strip=True),
                       "currency": self.options.currency}

        def key(self, record):
            return f"{record['price']}"
"""

from __future__ import annotations

import json
from typing import Any, ClassVar, Iterable

from pydantic import BaseModel, ConfigDict

from ..page import Page


class NoOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Extractor:
    #: unique name used in the job spec (``"extract": ["emails"]``)
    name: ClassVar[str]
    #: included when the job asks for ``"all"``
    in_all: ClassVar[bool] = True
    #: drop records whose :meth:`key` was already seen in this job
    dedupe: ClassVar[bool] = True
    #: pydantic model validating ``options``
    Options: ClassVar[type[BaseModel]] = NoOptions
    #: one-line description for ``GET /plugins``
    description: ClassVar[str] = ""

    def __init__(self, options: BaseModel | None = None) -> None:
        self.options = options if options is not None else self.Options()

    @classmethod
    def from_options(cls, options: dict[str, Any] | None) -> "Extractor":
        return cls(cls.Options.model_validate(options or {}))

    def extract(self, page: Page) -> Iterable[dict[str, Any]]:  # pragma: no cover - interface
        raise NotImplementedError

    def key(self, record: dict[str, Any]) -> str:
        """Deduplication key within one job (default: the whole record)."""
        return json.dumps(record, sort_keys=True, default=str)
