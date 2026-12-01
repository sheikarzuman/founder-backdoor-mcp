"""Overnight lead hunter (no LLM): RSS funding news + HN "Who is hiring?".

Precision over recall: a lead is only stored when its domain is evidenced
(a link in the article/post, or an email in the post) AND the domain has MX
records. We never guess a company's domain from its name.
"""

from __future__ import annotations

import csv
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import dns.exception
import dns.resolver
import feedparser
import httpx
from bs4 import BeautifulSoup

from src import db
from src.copy_rules import EMAIL_RE

FEEDS = {
    "inc42": "https://inc42.com/feed/",
    "yourstory": "https://yourstory.com/feed",
    "techcrunch": "https://techcrunch.com/category/startups/feed/",
}
HN_SEARCH = "https://hn.algolia.com/api/v1/search_by_date"
HN_ITEM = "https://hn.algolia.com/api/v1/items/{id}"
USER_AGENT = "founder-backdoor-mcp/0.1"
TIMEOUT = 15.0
MAX_PAGE_FETCHES = 15

_TITLE_RE = re.compile(
    r"^(?:Exclusive:\s*)?(?:[A-Za-z .]+-based\s+)?"
    r"(?P<name>[A-Z0-9][\w&.'\- ]{1,40}?)\s+"
    r"(?i:raises|raised|secures|secured|bags|bagged|lands|closes|picks up|snaps up|launches|launched|unveils)\b"
)
_STOP_FIRST_WORDS = {"how", "why", "what", "this", "these", "the", "top", "meet", "here", "india", "indian", "new"}
_EXCLUDED_SUFFIXES = (
    "twitter.com", "x.com", "linkedin.com", "facebook.com", "instagram.com", "youtube.com", "google.com",
    "crunchbase.com", "techcrunch.com", "inc42.com", "yourstory.com", "wikipedia.org", "medium.com",
    "substack.com", "github.com", "apple.com", "bit.ly", "t.co", "wordpress.com", "ycombinator.com",
    "lever.co", "greenhouse.io", "ashbyhq.com", "workable.com", "notion.site", "angel.co", "wellfound.com",
    "forms.gle", "calendly.com",
)
_MULTI_TLDS = ("co.in", "co.uk", "com.au", "co.jp", "com.sg")
_DOMAIN_RE = re.compile(r"^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}$")
_EMAIL_FIND = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_URL_FIND = re.compile(r"https?://[^\s<>\")]+")


@dataclass(frozen=True)
class Candidate:
    company_name: str
    email: str
    domain: str
    hook: str
    source_url: str


@dataclass
class HuntResult:
    new_leads: list[dict[str, Any]] = field(default_factory=list)
    candidates: int = 0
    skipped_no_mx: int = 0
    skipped_duplicate: int = 0


# ------------------------------------------------------------------- helpers

def clean_html(raw: str) -> str:
    return re.sub(r"\s+", " ", BeautifulSoup(raw or "", "html.parser").get_text(" ")).strip()


def registrable(host: str) -> str:
    """Crude registrable domain (last two labels, three for known multi-part TLDs)."""
    host = host.lower().strip(".").removeprefix("www.")
    parts = host.split(".")
    take = 3 if ".".join(parts[-2:]) in _MULTI_TLDS else 2
    return ".".join(parts[-take:])


def normalize_domain(raw: str | None) -> str | None:
    if not raw:
        return None
    domain = re.sub(r"^[a-z]+://", "", raw.strip().lower()).split("/")[0].split("?")[0].removeprefix("www.").strip(".")
    return domain if _DOMAIN_RE.match(domain) else None


def is_excluded_host(host: str) -> bool:
    host = host.lower()
    return any(host == s or host.endswith("." + s) for s in _EXCLUDED_SUFFIXES)


def has_mx(domain: str, resolver: Any = None) -> bool:
    """True when `domain` has a usable MX record (null-MX '.' means 'no mail')."""
    resolver = resolver or dns.resolver.Resolver()
    try:
        answers = resolver.resolve(domain, "MX", lifetime=5.0)
    except (dns.exception.DNSException, OSError):
        return False
    return any(str(getattr(r, "exchange", "")).rstrip(".") for r in answers)


def company_from_title(title: str) -> str | None:
    """'Acme raises $5M seed' -> 'Acme'. None for headlines that aren't about one startup."""
    m = _TITLE_RE.match(title.strip())
    if not m:
        return None
    name = m.group("name").strip(" -.'")
    words = name.split()
    if not 1 <= len(words) <= 4 or words[0].lower() in _STOP_FIRST_WORDS or len(name) < 2:
        return None
    return name


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def find_domain_in_html(html: str, company_name: str) -> str | None:
    """First outbound link whose host contains the company slug (e.g. 'Acme AI' -> acmeai.com)."""
    slug = slugify(company_name)
    if len(slug) < 3:
        return None
    for a in BeautifulSoup(html or "", "html.parser").find_all("a", href=True):
        host = (urlparse(a["href"]).hostname or "").lower()
        if not host or is_excluded_host(host):
            continue
        if slug in re.sub(r"[^a-z0-9]", "", registrable(host).rsplit(".", 1)[0]):
            return normalize_domain(registrable(host))
    return None


# --------------------------------------------------------------- RSS sources

def feed_candidates(client: httpx.Client, feeds: dict[str, str] | None = None) -> list[Candidate]:
    """Funding/launch articles -> candidates with an evidenced domain."""
    out: list[Candidate] = []
    fetches = 0
    for source, url in (feeds or FEEDS).items():
        try:
            resp = client.get(url)
            resp.raise_for_status()
        except httpx.HTTPError:
            continue
        for entry in feedparser.parse(resp.text).entries[:25]:
            title = clean_html(entry.get("title", ""))
            name = company_from_title(title)
            if not name:
                continue
            html = " ".join(
                [entry.get("summary", "")] + [c.get("value", "") for c in entry.get("content", [])]
            )
            domain = find_domain_in_html(html, name)
            link = entry.get("link", "")
            if not domain and link and fetches < MAX_PAGE_FETCHES:
                fetches += 1
                try:
                    page = client.get(link)
                    domain = find_domain_in_html(page.text, name) if page.status_code == 200 else None
                except httpx.HTTPError:
                    domain = None
            if domain:
                out.append(Candidate(name, f"founders@{domain}", domain, f"{title} ({source})", link))
    return out


# ---------------------------------------------------------------- HN source

def parse_hn_comment(text: str, item_id: Any) -> Candidate | None:
    """'Acme | Backend Eng | Remote | https://acme.io ... jobs@acme.io' -> Candidate."""
    if "|" not in text[:200]:
        return None
    parts = [p.strip() for p in text.split("|")]
    name = parts[0].strip(" *")
    if not 2 <= len(name) <= 50 or len(name.split()) > 5:
        return None
    emails = [e.lower() for e in _EMAIL_FIND.findall(text) if not re.search(r"no-?reply", e, re.I)]
    domain, email = None, None
    if emails:
        email = emails[0]
        domain = normalize_domain(email.split("@", 1)[1])
    else:
        for url in _URL_FIND.findall(text):
            host = urlparse(url).hostname or ""
            if host and not is_excluded_host(host):
                domain = normalize_domain(registrable(host))
                break
        email = f"founders@{domain}" if domain else None
    if not domain or not email or not EMAIL_RE.match(email):
        return None
    role = parts[1] if len(parts) > 1 else "roles"
    return Candidate(
        name, email, domain, f"Hiring on HN 'Who is hiring?': {role[:120]}",
        f"https://news.ycombinator.com/item?id={item_id}",
    )


def hn_candidates(client: httpx.Client, max_comments: int = 80) -> list[Candidate]:
    try:
        resp = client.get(HN_SEARCH, params={
            "query": "Ask HN: Who is hiring?", "tags": "story,author_whoishiring", "hitsPerPage": 5})
        resp.raise_for_status()
        story = next((h for h in resp.json().get("hits", []) if "who is hiring" in h.get("title", "").lower()), None)
        if not story:
            return []
        thread = client.get(HN_ITEM.format(id=story["objectID"]))
        thread.raise_for_status()
        children = thread.json().get("children", [])[:max_comments]
    except (httpx.HTTPError, ValueError):
        return []
    found = (parse_hn_comment(clean_html(c.get("text") or ""), c.get("id")) for c in children)
    return [c for c in found if c]


# ------------------------------------------------------------------- hunting

def hunt(
    conn: sqlite3.Connection,
    limit: int = 10,
    client: httpx.Client | None = None,
    mx_check: Callable[[str], bool] = has_mx,
) -> HuntResult:
    """Fetch all sources, MX-verify, dedupe, store up to `limit` new leads."""
    owns_client = client is None
    client = client or httpx.Client(timeout=TIMEOUT, headers={"User-Agent": USER_AGENT}, follow_redirects=True)
    try:
        candidates = hn_candidates(client) + feed_candidates(client)
    finally:
        if owns_client:
            client.close()
    result = HuntResult(candidates=len(candidates))
    mx_cache: dict[str, bool] = {}
    for c in candidates:
        if len(result.new_leads) >= limit:
            break
        if c.domain not in mx_cache:
            mx_cache[c.domain] = mx_check(c.domain)
        if not mx_cache[c.domain]:
            result.skipped_no_mx += 1
            continue
        lead_id = db.add_lead(
            conn, company_name=c.company_name, email=c.email, hook=c.hook, source_url=c.source_url, mx_valid=True
        )
        if lead_id is None:
            result.skipped_duplicate += 1
            continue
        result.new_leads.append(db.get_lead(conn, lead_id))
    return result


# ----------------------------------------------------------------------- CSV

def import_csv(
    conn: sqlite3.Connection, path: str | Path, mx_check: Callable[[str], bool] = has_mx
) -> dict[str, Any]:
    """Import `company_name,founder_name,founder_role,email,hook` rows. Invalid rows are reported."""
    imported, duplicates, errors = 0, 0, []
    with Path(path).expanduser().open(newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        missing = [c for c in ("company_name", "email") if c not in (reader.fieldnames or [])]
        if missing:
            raise ValueError(f"CSV missing required columns: {missing}")
        for line, rec in enumerate(reader, start=2):
            company, email = (rec.get("company_name") or "").strip(), (rec.get("email") or "").strip()
            if not company or not EMAIL_RE.match(email):
                errors.append(f"line {line}: invalid company_name/email")
                continue
            valid = mx_check(email.split("@", 1)[1].lower())
            lead_id = db.add_lead(
                conn, company_name=company, email=email,
                founder_name=(rec.get("founder_name") or "").strip() or None,
                founder_role=(rec.get("founder_role") or "").strip() or None,
                hook=(rec.get("hook") or "").strip() or None, source_url="csv", mx_valid=valid,
            )
            if lead_id is None:
                duplicates += 1
            else:
                imported += 1
                if not valid:
                    errors.append(f"line {line}: {email} domain has no MX; stored but hidden from pending")
    return {"imported": imported, "duplicates": duplicates, "warnings": errors}
