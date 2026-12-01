"""Overnight worker for cron/launchd:  python -m src.worker [--limit N] [--skip-replies]

Hunts new leads and syncs Gmail reply status. Never opens a browser: if Gmail
is not authorised it logs a warning and still completes the hunt.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src import db, gmail_service, scraper
from src.config import PROJECT_ROOT, get_settings

log = logging.getLogger("backdoor.worker")


def sync_replies() -> int | None:
    """Mark leads as replied when their Gmail thread has an inbound message.

    Returns the number of new replies, or None if Gmail is unavailable.
    """
    try:
        service = gmail_service.get_service(interactive=False)
    except gmail_service.GmailAuthError as exc:
        log.warning("reply check skipped: %s", exc)
        return None
    found = 0
    with db.open_db() as conn:
        for item in db.list_sent_open(conn):
            try:
                if gmail_service.check_thread_replies(item["gmail_thread_id"], service=service):
                    db.set_lead_status(conn, item["lead_id"], "replied")
                    found += 1
            except gmail_service.GmailError as exc:
                log.warning("thread %s: %s", item["gmail_thread_id"], exc)
    return found


def run(limit: int | None = None, skip_replies: bool = False) -> dict[str, int | None]:
    """One overnight pass. Returns counts for logging/tests."""
    limit = limit or get_settings().worker_lead_limit
    with db.open_db() as conn:
        result = scraper.hunt(conn, limit)
    log.info("hunt: %d new leads (%d candidates, %d no-MX, %d duplicates)",
             len(result.new_leads), result.candidates, result.skipped_no_mx, result.skipped_duplicate)
    replies = None if skip_replies else sync_replies()
    if replies is not None:
        log.info("replies detected: %d", replies)
    return {"new_leads": len(result.new_leads), "replies": replies}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="founder-backdoor overnight worker")
    parser.add_argument("--limit", type=int, default=None, help="max new leads this run")
    parser.add_argument("--skip-replies", action="store_true", help="don't check Gmail threads")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(PROJECT_ROOT / "worker.log"), logging.StreamHandler()],
    )
    try:
        run(args.limit, args.skip_replies)
    except Exception:  # last-resort: record the traceback for the morning
        log.exception("worker failed")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
