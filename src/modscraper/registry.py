"""Plugin registries for extractors and exporters.

Built-in plugins register themselves on import. Third-party plugins are plain
Python modules that use the same decorators; list them in the environment
variable ``SCRAPER_PLUGINS`` (comma separated module paths) and they are
imported at start-up by the CLI, the API and the worker.
"""

from __future__ import annotations

import importlib
import logging
import os
from typing import Generic, TypeVar

log = logging.getLogger(__name__)

T = TypeVar("T")


class Registry(Generic[T]):
    def __init__(self, kind: str) -> None:
        self.kind = kind
        self._items: dict[str, type[T]] = {}

    def register(self, cls: type[T]) -> type[T]:
        name = getattr(cls, "name", None)
        if not name or not isinstance(name, str):
            raise TypeError(f"{self.kind} plugin {cls!r} needs a string attribute 'name'")
        if name in self._items and self._items[name] is not cls:
            raise ValueError(f"{self.kind} '{name}' is already registered")
        self._items[name] = cls
        return cls

    def get(self, name: str) -> type[T]:
        try:
            return self._items[name]
        except KeyError:
            known = ", ".join(sorted(self._items)) or "-"
            raise ValueError(f"unknown {self.kind} '{name}' (known: {known})") from None

    def names(self) -> list[str]:
        return sorted(self._items)

    def items(self) -> list[tuple[str, type[T]]]:
        return sorted(self._items.items())

    def __contains__(self, name: object) -> bool:
        return name in self._items


# The concrete registries are created here and filled by the plugin packages.
extractors: Registry = Registry("extractor")
exporters: Registry = Registry("exporter")

_builtins_loaded = False


def load_builtins() -> None:
    """Import the built-in plugin packages (idempotent)."""
    global _builtins_loaded
    if _builtins_loaded:
        return
    importlib.import_module("modscraper.extractors")
    importlib.import_module("modscraper.exporters")
    _builtins_loaded = True


def load_plugins(modules: str | None = None) -> list[str]:
    """Import built-ins plus extra plugin modules (``SCRAPER_PLUGINS``)."""
    load_builtins()
    spec = modules if modules is not None else os.environ.get("SCRAPER_PLUGINS", "")
    loaded = []
    for mod in (m.strip() for m in spec.split(",")):
        if not mod:
            continue
        importlib.import_module(mod)
        loaded.append(mod)
        log.info("loaded plugin module %s", mod)
    return loaded
