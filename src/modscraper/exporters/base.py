"""Exporter plugin interface.

Lifecycle per job: ``open()`` -> ``write(batch)`` (any number of times) -> ``close()``.
``close()`` is always called, also when the job fails (``failed=True``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar

from pydantic import BaseModel, ConfigDict

from ..records import Record


class NoOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")


class UnsafeOutput(ValueError):
    """Raised when an output is not allowed for an untrusted (API) job."""


@dataclass
class RunContext:
    job_id: str
    #: base directory for file outputs
    output_dir: Path = field(default_factory=lambda: Path("."))
    #: False for jobs submitted via the API: restrict paths, DSNs and target hosts
    trusted: bool = True
    #: default database for the postgres exporter
    database_url: str | None = None
    #: block webhooks to private networks (untrusted jobs only)
    block_private_networks: bool = True
    allow_custom_dsn: bool = False
    #: server-wide proxies (PROXY_URLS), used unless the job brings its own
    default_proxy_urls: list[str] = field(default_factory=list)
    tags: dict[str, str] = field(default_factory=dict)


class Exporter:
    name: ClassVar[str]
    Options: ClassVar[type[BaseModel]] = NoOptions
    #: option filled by the shorthand "type:value", e.g. "json:out.json" -> path
    shorthand_field: ClassVar[str | None] = None
    description: ClassVar[str] = ""

    def __init__(self, options: BaseModel, ctx: RunContext) -> None:
        self.options = options
        self.ctx = ctx

    @classmethod
    def check(cls, options: BaseModel, ctx: RunContext) -> None:
        """Raise :class:`UnsafeOutput` if not allowed in ``ctx`` (called before the job runs)."""

    async def open(self) -> None:
        pass

    async def write(self, records: list[Record]) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    async def close(self, failed: bool = False) -> None:
        pass

    def describe(self) -> dict[str, Any]:
        """Short info stored in job stats (e.g. where the file went)."""
        return {"type": self.name}
