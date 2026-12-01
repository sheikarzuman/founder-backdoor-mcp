"""FastMCP server: the tools and resource Claude uses to run morning founder outreach.

Run over stdio:  python src/mcp_server.py   (never print to stdout: it carries the protocol)
Tool docstrings and type hints below become the MCP tool schemas Claude sees.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

if __package__ in (None, ""):  # launched as a script by an MCP host
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp.server.fastmcp import FastMCP

from src import db, gmail_service, scraper
from src.config import get_settings
from src.copy_rules import BANNED_PHRASES, EMAIL_RE, MAX_WORDS, validate_copy
from src.gmail_service import GmailAuthError, GmailError
from src.resume import extract_resume_text

mcp = FastMCP("founder-backdoor")

COPY_RULES = (
    f"Under {MAX_WORDS} words, plain text. Open with a specific funding/product hook. Include exactly one "
    "quantified proof-of-work metric from the resume (never invent numbers). End with a 10-minute chat ask. "
    f"Never use: {', '.join(BANNED_PHRASES)}."
)


def _err(message: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "error": message, **extra}


# ------------------------------------------------------------------- resource

@mcp.resource("resume://profile")
def resume_profile() -> str:
    """The user's resume text plus name and target roles, so Claude has full context."""
    with db.open_db() as conn:
        path = db.get_config(conn, "resume_path")
        roles = db.get_config(conn, "target_roles", "")
        name = db.get_config(conn, "user_name", "")
    if not path:
        return "No resume configured yet. Call the setup_profile tool first."
    try:
        text = extract_resume_text(path)
    except (FileNotFoundError, ValueError) as exc:
        return f"Resume unavailable: {exc}"
    return f"NAME: {name or '(not set)'}\nTARGET ROLES: {roles or '(not set)'}\n\nRESUME:\n{text}"


# ---------------------------------------------------------------------- tools

@mcp.tool()
def setup_profile(resume_pdf_path: str, target_roles: str, user_name: str = "") -> dict[str, Any]:
    """Validate the PDF resume, save profile config, and run Gmail OAuth if token.json is missing.

    Args:
        resume_pdf_path: Absolute path to the user's text-based PDF resume.
        target_roles: Comma-separated roles the user wants, e.g. "Product Manager, Business Analyst".
        user_name: Name to sign emails with (optional).
    """
    try:
        text = extract_resume_text(resume_pdf_path)
    except (FileNotFoundError, ValueError, OSError) as exc:
        return _err(str(exc))
    with db.open_db() as conn:
        db.set_config(conn, "resume_path", str(Path(resume_pdf_path).expanduser().resolve()))
        db.set_config(conn, "target_roles", target_roles.strip())
        db.set_config(conn, "user_name", user_name.strip())
    gmail_status = "already authorised"
    if not get_settings().token_file.exists():
        try:
            gmail_service.get_service()
            gmail_status = "authorised just now"
        except (GmailAuthError, GmailError) as exc:
            gmail_status = f"NOT authorised: {exc}"
    return {"ok": True, "resume_chars": len(text), "target_roles": target_roles.strip(), "gmail": gmail_status}


@mcp.tool()
def hunt_new_leads(limit: int = 10) -> dict[str, Any]:
    """Scrape Inc42, YourStory, TechCrunch and HN 'Who is hiring?' now; return newly stored leads.

    Only leads with an evidenced domain and valid MX records are stored. Takes up to a minute.

    Args:
        limit: Max new leads to store (1-50).
    """
    with db.open_db() as conn:
        result = scraper.hunt(conn, max(1, min(limit, 50)))
    return {
        "ok": True, "count": len(result.new_leads), "new_leads": result.new_leads,
        "candidates_seen": result.candidates, "skipped_no_mx": result.skipped_no_mx,
        "skipped_duplicate": result.skipped_duplicate,
    }


@mcp.tool()
def get_pending_leads(limit: int = 5) -> dict[str, Any]:
    """Fetch uncontacted, mail-verified leads to draft pitches for.

    Args:
        limit: Max leads to return (1-25).
    """
    with db.open_db() as conn:
        leads = db.list_pending(conn, max(1, min(limit, 25)))
    return {"ok": True, "count": len(leads), "leads": leads, "copy_rules": COPY_RULES}


@mcp.tool()
def import_leads_csv(csv_path: str) -> dict[str, Any]:
    """Bulk-import leads from a CSV with columns company_name,founder_name,founder_role,email,hook.

    Duplicates (same company or email) are skipped; domains without MX records are hidden from pending.

    Args:
        csv_path: Absolute path to the CSV file.
    """
    try:
        with db.open_db() as conn:
            return {"ok": True, **scraper.import_csv(conn, csv_path)}
    except (OSError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
def save_and_draft_email(
    lead_id: int,
    to_email: str,
    subject: str,
    body: str,
    send_immediately: bool = False,
    thread_id: str | None = None,
) -> dict[str, Any]:
    """Create a Gmail Draft (default) or send immediately, and update the lead's status.

    ONLY set send_immediately=true after the user has explicitly approved this exact email.
    Copy rules are enforced server-side (word limit, banned phrases, plain text).
    For a follow-up bump, pass the original email's `thread_id` and send_immediately=true.

    Args:
        lead_id: Id from get_pending_leads / get_followup_candidates.
        to_email: Recipient address (normally the lead's email).
        subject: Single-line subject.
        body: Plain-text body.
        send_immediately: Send now instead of saving a draft.
        thread_id: Gmail thread id when sending a follow-up in an existing thread.
    """
    if not EMAIL_RE.match(to_email.strip()):
        return _err("to_email is not a valid address")
    to_email = to_email.strip()
    is_followup = thread_id is not None
    violations = validate_copy(subject, body, is_followup)
    if violations:
        return _err("copy rules violated; rewrite and retry", violations=violations)

    settings = get_settings()
    with db.open_db() as conn:
        lead = db.get_lead(conn, lead_id)
        if lead is None:
            return _err(f"lead {lead_id} not found")
        original = None
        if is_followup:
            original = db.get_outreach_by_thread(conn, thread_id)
            if original is None or original["lead_id"] != lead_id or lead["status"] != "sent":
                return _err("no matching sent email for this lead/thread (already replied or not sent?)")
            if original["followup_sent"]:
                return _err("a follow-up was already sent for this thread")
            if not send_immediately:
                return _err("follow-ups are sent in-thread: set send_immediately=true after user approval")
        elif lead["status"] not in ("pending", "drafted"):
            return _err(f"lead is already '{lead['status']}'")

        try:
            if not send_immediately:
                draft = gmail_service.create_draft(to_email, subject, body)
                outreach_id = db.add_outreach(
                    conn, lead_id, subject, body, gmail_draft_id=draft.draft_id, gmail_thread_id=draft.thread_id
                )
                db.set_lead_status(conn, lead_id, "drafted")
                return {"ok": True, "action": "draft_created", "gmail_draft_id": draft.draft_id,
                        "outreach_id": outreach_id}
            if db.count_sent_today(conn) >= settings.max_sends_per_day:
                return _err(f"daily send cap ({settings.max_sends_per_day}) reached; create drafts instead")
            sent_thread = gmail_service.send_email(to_email, subject, body, thread_id=thread_id)
        except (GmailAuthError, GmailError) as exc:
            return _err(str(exc))

        outreach_id = db.add_outreach(conn, lead_id, subject, body, gmail_thread_id=sent_thread, sent=True)
        if original is not None:
            db.mark_followup_sent(conn, original["id"])
            db.mark_followup_sent(conn, outreach_id)
        else:
            db.set_lead_status(conn, lead_id, "sent")
        return {"ok": True, "action": "followup_sent" if original else "sent",
                "gmail_thread_id": sent_thread, "outreach_id": outreach_id}


@mcp.tool()
def get_followup_candidates(hours_elapsed: int = 72) -> dict[str, Any]:
    """Return sent emails with no reply after `hours_elapsed`, ready for a 2-sentence follow-up bump.

    Checks each Gmail thread first; leads who replied are marked 'replied' and excluded.

    Args:
        hours_elapsed: Minimum hours since the original email was sent.
    """
    candidates, replied = [], 0
    try:
        with db.open_db() as conn:
            for item in db.list_followup_due(conn, max(1, hours_elapsed)):
                if gmail_service.check_thread_replies(item["gmail_thread_id"]):
                    db.set_lead_status(conn, item["lead_id"], "replied")
                    replied += 1
                    continue
                candidates.append({
                    "lead_id": item["lead_id"], "company_name": item["company_name"],
                    "founder_name": item["founder_name"], "to_email": item["email"],
                    "thread_id": item["gmail_thread_id"], "original_subject": item["subject"],
                    "original_body": item["body"], "sent_at": item["sent_at"],
                })
    except (GmailAuthError, GmailError) as exc:
        return _err(str(exc))
    return {"ok": True, "count": len(candidates), "newly_detected_replies": replied,
            "candidates": candidates,
            "instructions": "Write exactly 2 polite sentences per candidate, then get user approval before sending."}


@mcp.tool()
def get_outreach_stats() -> dict[str, Any]:
    """Totals: leads, drafts created, emails sent, replies detected, reply rate (%)."""
    with db.open_db() as conn:
        return {"ok": True, **db.get_stats(conn)}


if __name__ == "__main__":
    mcp.run(transport="stdio")
