from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any


@dataclass
class Record:
    """One extracted item, as handed to exporters."""

    kind: str  # extractor name, e.g. "emails"
    url: str  # page the item was found on
    data: dict[str, Any]
    job_id: str | None = None
    scraped_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "kind": self.kind,
            "url": self.url,
            "scraped_at": self.scraped_at,
            "data": self.data,
        }
