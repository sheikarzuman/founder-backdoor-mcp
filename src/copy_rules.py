"""Server-side guardrails for outgoing copy (the SKILL teaches them; this enforces them)."""

from __future__ import annotations

import re

MAX_WORDS = 85
FOLLOWUP_MAX_WORDS = 60
BANNED_PHRASES = (
    "passionate", "synergy", "hope this finds you well", "hope this email finds you",
    "reaching out", "touch base", "circle back", "rockstar", "ninja", "game-changer",
    "thrilled", "excited to", "leverage", "i came across",
)
EMAIL_RE = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[A-Za-z]{2,}$")


def word_count(text: str) -> int:
    return len(text.split())


def validate_copy(subject: str, body: str, is_followup: bool = False) -> list[str]:
    """Return rule violations; an empty list means the copy may be saved/sent."""
    problems: list[str] = []
    if not subject.strip() or "\n" in subject or "\r" in subject:
        problems.append("subject must be a non-empty single line")
    limit = FOLLOWUP_MAX_WORDS if is_followup else MAX_WORDS
    if word_count(body) >= limit:
        problems.append(f"body must be under {limit} words (got {word_count(body)})")
    lowered = body.lower()
    problems.extend(f'banned phrase: "{p}"' for p in BANNED_PHRASES if p in lowered)
    if re.search(r"<[a-z/][^>]*>|\*\*", body):
        problems.append("body must be plain text (no HTML/markdown)")
    return problems
