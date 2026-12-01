"""Paths and limits, read from the environment / `.env`.

Relative paths resolve against the repo root (not the CWD) because MCP hosts
launch the server from arbitrary working directories.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")


def _path(name: str, default: str) -> Path:
    p = Path(os.getenv(name) or default).expanduser()
    return p if p.is_absolute() else PROJECT_ROOT / p


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "").split("#")[0].strip() or default)
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    db_path: Path
    credentials_file: Path
    token_file: Path
    max_sends_per_day: int
    worker_lead_limit: int


def get_settings() -> Settings:
    """Snapshot of current settings (resolved at call time so tests can monkeypatch env)."""
    return Settings(
        db_path=_path("BACKDOOR_DB", "backdoor.db"),
        credentials_file=_path("GMAIL_CREDENTIALS_FILE", "credentials.json"),
        token_file=_path("GMAIL_TOKEN_FILE", "token.json"),
        max_sends_per_day=_int("MAX_SENDS_PER_DAY", 20),
        worker_lead_limit=_int("WORKER_LEAD_LIMIT", 25),
    )
