"""Gmail API wrapper: OAuth, drafts, sending (threaded), reply detection.

Every function accepts an optional `service` so tests can inject a fake.
`token.json` is written with 0600 permissions.
"""

from __future__ import annotations

import base64
import os
from email.message import EmailMessage
from typing import Any, NamedTuple

from src.config import get_settings

SCOPES = [
    "https://www.googleapis.com/auth/gmail.compose",   # create drafts + send
    "https://www.googleapis.com/auth/gmail.readonly",  # read threads for reply detection
]
_cache: dict[str, Any] = {}


class GmailAuthError(RuntimeError):
    """OAuth is missing/expired and cannot be completed in this context."""


class GmailError(RuntimeError):
    """Gmail API call failed."""


class DraftResult(NamedTuple):
    draft_id: str
    thread_id: str


def authenticate_gmail(interactive: bool = True) -> Any:
    """Return a Gmail service. Runs the browser consent flow once if `interactive`.

    With `interactive=False` (cron/launchd) raises GmailAuthError instead of opening a browser.
    """
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    s = get_settings()
    creds = Credentials.from_authorized_user_file(str(s.token_file), SCOPES) if s.token_file.exists() else None
    try:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
    except RefreshError:
        creds = None
    if not creds or not creds.valid:
        if not interactive:
            raise GmailAuthError("Gmail not authorised. Run the `setup_profile` tool first.")
        if not s.credentials_file.exists():
            raise GmailAuthError(f"{s.credentials_file} not found. Download Desktop OAuth credentials (see README).")
        creds = InstalledAppFlow.from_client_secrets_file(str(s.credentials_file), SCOPES).run_local_server(port=0)
    fd = os.open(s.token_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(creds.to_json())
    return build("gmail", "v1", credentials=creds, cache_discovery=False)


def get_service(interactive: bool = True) -> Any:
    """Cached service (one per process)."""
    if "service" not in _cache:
        _cache["service"] = authenticate_gmail(interactive=interactive)
    return _cache["service"]


def _raw_message(to: str, subject: str, body: str, headers: dict[str, str] | None = None) -> str:
    msg = EmailMessage()
    msg["To"], msg["Subject"] = to, subject  # EmailMessage rejects header injection (newlines)
    for key, value in (headers or {}).items():
        msg[key] = value
    msg.set_content(body)
    return base64.urlsafe_b64encode(msg.as_bytes()).decode()


def _reply_headers(service: Any, thread_id: str) -> dict[str, str]:
    thread = service.users().threads().get(
        userId="me", id=thread_id, format="metadata", metadataHeaders=["Message-ID", "References"]
    ).execute()
    headers = {h["name"].lower(): h["value"] for h in thread["messages"][-1]["payload"]["headers"]}
    message_id = headers.get("message-id", "")
    if not message_id:
        return {}
    return {"In-Reply-To": message_id, "References": f"{headers.get('references', '')} {message_id}".strip()}


def create_draft(to: str, subject: str, body: str, service: Any = None) -> DraftResult:
    """Create a plain-text draft in the user's Gmail Drafts folder."""
    svc = service or get_service()
    try:
        draft = svc.users().drafts().create(
            userId="me", body={"message": {"raw": _raw_message(to, subject, body)}}
        ).execute()
    except Exception as exc:
        raise GmailError(f"could not create draft: {exc}") from exc
    return DraftResult(draft["id"], draft.get("message", {}).get("threadId", ""))


def send_email(to: str, subject: str, body: str, thread_id: str | None = None, service: Any = None) -> str:
    """Send a plain-text email (threaded if `thread_id`). Returns the Gmail thread id."""
    svc = service or get_service()
    payload: dict[str, Any] = {}
    try:
        headers = _reply_headers(svc, thread_id) if thread_id else None
        if thread_id:
            payload["threadId"] = thread_id
        payload["raw"] = _raw_message(to, subject, body, headers)
        return svc.users().messages().send(userId="me", body=payload).execute()["threadId"]
    except Exception as exc:
        raise GmailError(f"send failed: {exc}") from exc


def check_thread_replies(thread_id: str, service: Any = None) -> bool:
    """True if anyone other than the user has written in this thread."""
    svc = service or get_service()
    try:
        me = svc.users().getProfile(userId="me").execute()["emailAddress"].lower()
        thread = svc.users().threads().get(
            userId="me", id=thread_id, format="metadata", metadataHeaders=["From"]
        ).execute()
    except Exception as exc:
        raise GmailError(f"could not read thread {thread_id}: {exc}") from exc
    for message in thread.get("messages", []):
        sender = next((h["value"] for h in message["payload"]["headers"] if h["name"].lower() == "from"), "")
        if me not in sender.lower():
            return True
    return False
