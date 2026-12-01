"""Local SQLite layer (`backdoor.db`): leads, outreach, config.

Readers return plain dicts; writers issue SQL and never mutate caller data.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

LEAD_STATUSES = ("pending", "drafted", "sent", "replied", "skipped")

SCHEMA = """
CREATE TABLE IF NOT EXISTS leads (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    company_name  TEXT NOT NULL,
    founder_name  TEXT,
    founder_role  TEXT,
    email         TEXT NOT NULL,
    hook          TEXT,
    source_url    TEXT,
    mx_valid      INTEGER NOT NULL DEFAULT 1,
    status        TEXT NOT NULL DEFAULT 'pending'
                  CHECK (status IN ('pending','drafted','sent','replied','skipped')),
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_leads_status ON leads(status);

CREATE TABLE IF NOT EXISTS outreach (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    lead_id          INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
    subject          TEXT NOT NULL,
    body             TEXT NOT NULL,
    gmail_draft_id   TEXT,
    gmail_thread_id  TEXT,
    sent_at          TEXT,
    followup_sent    INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_outreach_lead ON outreach(lead_id);

CREATE TABLE IF NOT EXISTS config (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def now_iso() -> str:
    """Current UTC time, ISO-8601, second precision."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def open_db(path: str | Path | None = None) -> Iterator[sqlite3.Connection]:
    """Open + initialise the database; commit and close on exit."""
    from src.config import get_settings

    conn = sqlite3.connect(str(path or get_settings().db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def _one(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


# ---------------------------------------------------------------------- config

def set_config(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO config (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def get_config(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM config WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


# ----------------------------------------------------------------------- leads

def add_lead(
    conn: sqlite3.Connection,
    *,
    company_name: str,
    email: str,
    founder_name: str | None = None,
    founder_role: str | None = None,
    hook: str | None = None,
    source_url: str | None = None,
    mx_valid: bool = True,
) -> int | None:
    """Insert a lead; returns its id, or None if company or email already exists."""
    dup = conn.execute(
        "SELECT 1 FROM leads WHERE lower(company_name) = lower(?) OR lower(email) = lower(?) LIMIT 1",
        (company_name, email),
    ).fetchone()
    if dup:
        return None
    cur = conn.execute(
        """INSERT INTO leads (company_name, founder_name, founder_role, email, hook, source_url,
                              mx_valid, status, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)""",
        (company_name, founder_name, founder_role, email.lower(), hook, source_url, int(mx_valid), now_iso()),
    )
    return int(cur.lastrowid)


def get_lead(conn: sqlite3.Connection, lead_id: int) -> dict[str, Any] | None:
    return _one(conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone())


def list_pending(conn: sqlite3.Connection, limit: int = 5) -> list[dict[str, Any]]:
    """Uncontacted, mail-capable leads, oldest first."""
    rows = conn.execute(
        "SELECT * FROM leads WHERE status = 'pending' AND mx_valid = 1 ORDER BY id ASC LIMIT ?", (limit,)
    ).fetchall()
    return [dict(r) for r in rows]


def set_lead_status(conn: sqlite3.Connection, lead_id: int, status: str) -> None:
    if status not in LEAD_STATUSES:
        raise ValueError(f"invalid status: {status}")
    conn.execute("UPDATE leads SET status = ? WHERE id = ?", (status, lead_id))


# -------------------------------------------------------------------- outreach

def add_outreach(
    conn: sqlite3.Connection,
    lead_id: int,
    subject: str,
    body: str,
    *,
    gmail_draft_id: str | None = None,
    gmail_thread_id: str | None = None,
    sent: bool = False,
) -> int:
    cur = conn.execute(
        """INSERT INTO outreach (lead_id, subject, body, gmail_draft_id, gmail_thread_id, sent_at)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (lead_id, subject, body, gmail_draft_id, gmail_thread_id, now_iso() if sent else None),
    )
    return int(cur.lastrowid)


def get_outreach_by_thread(conn: sqlite3.Connection, thread_id: str) -> dict[str, Any] | None:
    """The original (non-follow-up) sent outreach for a thread."""
    return _one(conn.execute(
        "SELECT * FROM outreach WHERE gmail_thread_id = ? AND sent_at IS NOT NULL ORDER BY id ASC LIMIT 1",
        (thread_id,),
    ).fetchone())


def mark_followup_sent(conn: sqlite3.Connection, outreach_id: int) -> None:
    conn.execute("UPDATE outreach SET followup_sent = 1 WHERE id = ?", (outreach_id,))


def list_sent_open(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Sent outreach (with thread ids) whose lead has not replied yet."""
    rows = conn.execute(
        """SELECT o.*, l.company_name, l.founder_name, l.email
           FROM outreach o JOIN leads l ON l.id = o.lead_id
           WHERE o.sent_at IS NOT NULL AND o.gmail_thread_id IS NOT NULL AND l.status = 'sent'"""
    ).fetchall()
    return [dict(r) for r in rows]


def list_followup_due(
    conn: sqlite3.Connection, hours: int = 72, now: datetime | None = None
) -> list[dict[str, Any]]:
    """Sent, un-replied, un-bumped outreach older than `hours`."""
    cutoff = ((now or datetime.now(timezone.utc)) - timedelta(hours=hours)).isoformat(timespec="seconds")
    return [d for d in list_sent_open(conn) if d["sent_at"] <= cutoff and not d["followup_sent"]]


def count_sent_today(conn: sqlite3.Connection) -> int:
    today = datetime.now(timezone.utc).date().isoformat()
    return int(conn.execute("SELECT COUNT(*) AS n FROM outreach WHERE sent_at >= ?", (today,)).fetchone()["n"])


def get_stats(conn: sqlite3.Connection) -> dict[str, Any]:
    def n(sql: str) -> int:
        return int(conn.execute(sql).fetchone()["n"])

    sent = n("SELECT COUNT(DISTINCT lead_id) AS n FROM outreach WHERE sent_at IS NOT NULL")
    replies = n("SELECT COUNT(*) AS n FROM leads WHERE status = 'replied'")
    return {
        "total_leads": n("SELECT COUNT(*) AS n FROM leads"),
        "pending_leads": n("SELECT COUNT(*) AS n FROM leads WHERE status = 'pending' AND mx_valid = 1"),
        "drafts_created": n("SELECT COUNT(*) AS n FROM outreach WHERE gmail_draft_id IS NOT NULL"),
        "emails_sent": sent,
        "replies_detected": replies,
        "reply_rate_pct": round(100 * replies / sent, 1) if sent else 0.0,
    }
