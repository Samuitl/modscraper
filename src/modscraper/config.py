"""Settings from environment variables (see .env.example)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _bool(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    return default if v is None else v.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Settings:
    database_url: str | None
    api_key: str | None
    output_dir: Path
    block_private_networks: bool
    allow_custom_dsn: bool
    poll_seconds: float
    stale_seconds: int
    max_attempts: int
    heartbeat_seconds: int
    max_pending_jobs: int
    proxy_urls: list[str]
    log_level: str

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            database_url=os.environ.get("DATABASE_URL") or None,
            api_key=os.environ.get("API_KEY") or None,
            output_dir=Path(os.environ.get("OUTPUT_DIR", "./data")),
            block_private_networks=_bool("BLOCK_PRIVATE_NETWORKS", True),
            allow_custom_dsn=_bool("ALLOW_CUSTOM_DSN", False),
            poll_seconds=float(os.environ.get("WORKER_POLL_SECONDS", "2")),
            stale_seconds=int(os.environ.get("JOB_STALE_SECONDS", "300")),
            max_attempts=int(os.environ.get("JOB_MAX_ATTEMPTS", "3")),
            heartbeat_seconds=int(os.environ.get("WORKER_HEARTBEAT_SECONDS", "20")),
            max_pending_jobs=int(os.environ.get("MAX_PENDING_JOBS", "10000")),
            # default proxies for every job (e.g. your own rotator); set by the admin, so
            # they may point to internal hosts. Comma separated.
            proxy_urls=[p.strip() for p in os.environ.get("PROXY_URLS", "").split(",") if p.strip()],
            log_level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        )

    def require_db(self) -> str:
        if not self.database_url:
            raise SystemExit("DATABASE_URL is not set (e.g. postgresql://scraper:scraper@localhost:5432/scraper)")
        return self.database_url
