"""Tests: DB, MX checks, scraping parsers/hunt, Gmail wrapper, MCP registration and tool flows."""

from __future__ import annotations

import asyncio
import base64
import json
import sqlite3
from datetime import datetime, timedelta, timezone

import dns.resolver
import httpx
import pytest

from src import copy_rules, db, gmail_service, mcp_server, scraper, worker
from src.gmail_service import GmailAuthError

GOOD_BODY = (
    "Hi Asha,\n\nVoltloop's $4M seed for battery-swap networks caught my eye. At my last role I cut "
    "reporting time 30% by building real-time IoT pipelines.\n\nOpen to a 10-minute chat this week?\n\nSheik"
)


# ----------------------------------------------------------------- fixtures

@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    monkeypatch.setenv("BACKDOOR_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("GMAIL_TOKEN_FILE", str(tmp_path / "token.json"))
    monkeypatch.setenv("MAX_SENDS_PER_DAY", "20")
    gmail_service._cache.clear()


class _Exec:
    def __init__(self, value):
        self.value = value

    def execute(self):
        return self.value


class FakeGmail:
    """Minimal stand-in for the Gmail API resource chain."""

    def __init__(self, me="me@example.com"):
        self.me, self.sent, self.drafts_created, self.thread_data = me, [], [], {}

    def users(self): return self
    def drafts(self): return self
    def messages(self): return self
    def threads(self): return self
    def getProfile(self, userId): return _Exec({"emailAddress": self.me})

    def create(self, userId, body):
        self.drafts_created.append(body)
        return _Exec({"id": "draft-1", "message": {"threadId": "thread-draft"}})

    def send(self, userId, body):
        self.sent.append(body)
        return _Exec({"threadId": body.get("threadId", "thread-new")})

    def get(self, userId, id, format, metadataHeaders):
        return _Exec(self.thread_data[id])


@pytest.fixture
def gmail(monkeypatch):
    fake = FakeGmail()
    monkeypatch.setattr(gmail_service, "get_service", lambda interactive=True: fake)
    return fake


def _thread(*senders, message_id="<orig@mail>"):
    return {"messages": [
        {"payload": {"headers": [{"name": "From", "value": s}, {"name": "Message-ID", "value": message_id}]}}
        for s in senders
    ]}


def _add(conn, name="Voltloop", email="asha@voltloop.io", **kw):
    return db.add_lead(conn, company_name=name, email=email, hook="Raised $4M seed", **kw)


# ---------------------------------------------------------------------- DB

def test_add_lead_dedupes_by_company_and_email():
    with db.open_db() as conn:
        assert _add(conn) is not None
        assert _add(conn, name="VOLTLOOP", email="other@x.io") is None
        assert _add(conn, name="Other", email="ASHA@voltloop.io") is None


def test_pending_excludes_invalid_mx_and_non_pending():
    with db.open_db() as conn:
        ok = _add(conn)
        _add(conn, "NoMail", "a@nomail.io", mx_valid=False)
        sent = _add(conn, "Sent Co", "a@sent.io")
        db.set_lead_status(conn, sent, "sent")
        assert [lead["id"] for lead in db.list_pending(conn)] == [ok]


def test_invalid_status_rejected():
    with db.open_db() as conn:
        lead = _add(conn)
        with pytest.raises(ValueError):
            db.set_lead_status(conn, lead, "bogus")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE leads SET status = 'bogus' WHERE id = ?", (lead,))


def test_config_roundtrip_and_overwrite():
    with db.open_db() as conn:
        db.set_config(conn, "user_name", "A")
        db.set_config(conn, "user_name", "B")
        assert db.get_config(conn, "user_name") == "B"
        assert db.get_config(conn, "missing", "dflt") == "dflt"


def test_followup_due_respects_age_and_flags():
    with db.open_db() as conn:
        lead = _add(conn)
        db.set_lead_status(conn, lead, "sent")
        oid = db.add_outreach(conn, lead, "s", "b", gmail_thread_id="t1", sent=True)
        assert db.list_followup_due(conn, 72) == []
        later = datetime.now(timezone.utc) + timedelta(hours=73)
        assert [d["id"] for d in db.list_followup_due(conn, 72, now=later)] == [oid]
        db.mark_followup_sent(conn, oid)
        assert db.list_followup_due(conn, 72, now=later) == []


def test_stats_reply_rate():
    with db.open_db() as conn:
        for i, status in enumerate(["sent", "replied", "pending"]):
            lead = _add(conn, f"C{i}", f"a@c{i}.io")
            db.set_lead_status(conn, lead, status)
            if status != "pending":
                db.add_outreach(conn, lead, "s", "b", gmail_thread_id=f"t{i}", sent=True)
        stats = db.get_stats(conn)
    assert (stats["total_leads"], stats["emails_sent"], stats["replies_detected"]) == (3, 2, 1)
    assert stats["reply_rate_pct"] == 50.0


# --------------------------------------------------------------------- MX

class _MX:
    def __init__(self, exchange): self.exchange = exchange


class _Resolver:
    def __init__(self, result): self.result = result

    def resolve(self, domain, rdtype, **kw):
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def test_has_mx_true_false_and_null_mx():
    assert scraper.has_mx("a.io", _Resolver([_MX("mx.a.io.")]))
    assert not scraper.has_mx("a.io", _Resolver(dns.resolver.NXDOMAIN()))
    assert not scraper.has_mx("a.io", _Resolver(dns.resolver.NoAnswer()))
    assert not scraper.has_mx("a.io", _Resolver([_MX(".")]))


# ------------------------------------------------------------ parsing helpers

@pytest.mark.parametrize("title,expected", [
    ("Acme raises $5M in seed round", "Acme"),
    ("Bengaluru-based Zippy Labs secures Series A", "Zippy Labs"),
    ("How startups raise money in 2026", None),
    ("The best AI tools launches today", None),
])
def test_company_from_title(title, expected):
    assert scraper.company_from_title(title) == expected


def test_find_domain_in_html_matches_slug_and_skips_social():
    html = ('<a href="https://twitter.com/acme">t</a><a href="https://techcrunch.com/x">x</a>'
            '<a href="https://www.acme.io/about">site</a>')
    assert scraper.find_domain_in_html(html, "Acme") == "acme.io"
    assert scraper.find_domain_in_html(html, "Unrelated Co") is None


def test_parse_hn_comment_email_url_and_ats():
    with_email = scraper.parse_hn_comment("Acme | Backend Eng | Remote | email jobs@acme.io to apply", 1)
    assert (with_email.email, with_email.domain) == ("jobs@acme.io", "acme.io")
    with_url = scraper.parse_hn_comment("Beta | PM | NYC | https://www.beta.dev/careers", 2)
    assert with_url.email == "founders@beta.dev"
    assert scraper.parse_hn_comment("Gamma | PM | https://jobs.lever.co/gamma", 3) is None
    assert scraper.parse_hn_comment("no pipe here, just text", 4) is None


# ------------------------------------------------------------------- hunting

RSS = """<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>
<item><title>Acme raises $5M seed</title><link>https://inc42.com/a</link>
<description>&lt;p&gt;See &lt;a href="https://acme.io"&gt;Acme&lt;/a&gt;&lt;/p&gt;</description></item>
<item><title>Ghost raises $1M</title><link>https://inc42.com/g</link><description>no links</description></item>
</channel></rss>"""


def _mock_client():
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "inc42.com/feed" in url:
            return httpx.Response(200, text=RSS)
        if "search_by_date" in url:
            return httpx.Response(200, json={"hits": [{"title": "Ask HN: Who is hiring? (Dec)", "objectID": "9"}]})
        if "/items/9" in url:
            return httpx.Response(200, json={"children": [
                {"id": 11, "text": "Beta | Data Eng | Remote | <a href='https://beta.dev'>x</a> hi@beta.dev"}]})
        return httpx.Response(404)

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_hunt_stores_mx_valid_leads_and_dedupes():
    with db.open_db() as conn:
        first = scraper.hunt(conn, 10, client=_mock_client(), mx_check=lambda d: d != "beta.dev")
        assert [lead["company_name"] for lead in first.new_leads] == ["Acme"]
        assert first.skipped_no_mx == 1
        second = scraper.hunt(conn, 10, client=_mock_client(), mx_check=lambda d: True)
        assert [lead["company_name"] for lead in second.new_leads] == ["Beta"]
        assert second.skipped_duplicate == 1


def test_hunt_respects_limit():
    with db.open_db() as conn:
        assert len(scraper.hunt(conn, 1, client=_mock_client(), mx_check=lambda d: True).new_leads) == 1


def test_import_csv_validates_rows(tmp_path):
    f = tmp_path / "l.csv"
    f.write_text("company_name,founder_name,founder_role,email,hook\n"
                 "Zed,Zoe,CEO,zoe@zed.io,Raised\nBad,,,not-an-email,x\nZed,,,zoe@zed.io,dup\n")
    with db.open_db() as conn:
        out = scraper.import_csv(conn, f, mx_check=lambda d: True)
    assert (out["imported"], out["duplicates"], len(out["warnings"])) == (1, 1, 1)


def test_import_csv_requires_columns(tmp_path):
    f = tmp_path / "l.csv"
    f.write_text("name,mail\nx,y\n")
    with db.open_db() as conn, pytest.raises(ValueError):
        scraper.import_csv(conn, f)


# --------------------------------------------------------------- copy rules

def test_copy_rules_flag_violations():
    assert copy_rules.validate_copy("hello", GOOD_BODY) == []
    assert copy_rules.validate_copy("hello", "I am passionate about synergy")
    assert copy_rules.validate_copy("hello", "word " * 90)
    assert copy_rules.validate_copy("bad\nsubject", GOOD_BODY)
    assert copy_rules.validate_copy("s", "word " * 70, is_followup=True)


# --------------------------------------------------------------------- Gmail

def test_send_email_threads_reply_headers(gmail):
    gmail.thread_data["t1"] = _thread("me@example.com", "founder@x.io", message_id="<m2@mail>")
    assert gmail_service.send_email("a@x.io", "Re: hi", "body", thread_id="t1") == "t1"
    payload = gmail.sent[0]
    raw = base64.urlsafe_b64decode(payload["raw"]).decode()
    assert payload["threadId"] == "t1" and "In-Reply-To: <m2@mail>" in raw


def test_create_draft_returns_ids(gmail):
    result = gmail_service.create_draft("a@x.io", "s", "b")
    assert (result.draft_id, result.thread_id) == ("draft-1", "thread-draft")


def test_check_thread_replies(gmail):
    gmail.thread_data["mine"] = _thread("Me <me@example.com>")
    gmail.thread_data["theirs"] = _thread("Me <me@example.com>", "Founder <f@x.io>")
    assert not gmail_service.check_thread_replies("mine")
    assert gmail_service.check_thread_replies("theirs")


def test_header_injection_rejected():
    with pytest.raises(ValueError):
        gmail_service._raw_message("a@x.io", "hi\nBcc: evil@x.io", "b")


# ----------------------------------------------------------------------- MCP

EXPECTED_TOOLS = {
    "setup_profile", "hunt_new_leads", "get_pending_leads", "import_leads_csv",
    "save_and_draft_email", "get_followup_candidates", "get_outreach_stats",
}


def test_mcp_tools_and_resource_registered():
    tools = asyncio.run(mcp_server.mcp.list_tools())
    assert {t.name for t in tools} == EXPECTED_TOOLS
    schema = next(t for t in tools if t.name == "save_and_draft_email").inputSchema
    assert set(schema["required"]) == {"lead_id", "to_email", "subject", "body"}
    resources = asyncio.run(mcp_server.mcp.list_resources())
    assert "resume://profile" in {str(r.uri) for r in resources}


def test_setup_profile_and_resume_resource(tmp_path, monkeypatch):
    resume = tmp_path / "r.txt"
    resume.write_text("Cut reporting time by 30%.")

    def no_auth(interactive=True):
        raise GmailAuthError("no credentials.json")

    monkeypatch.setattr(gmail_service, "get_service", no_auth)
    out = mcp_server.setup_profile(str(resume), "PM, Analyst", "Sheik")
    assert out["ok"] and "NOT authorised" in out["gmail"]
    text = mcp_server.resume_profile()
    assert "Cut reporting time by 30%" in text and "PM, Analyst" in text
    assert not mcp_server.setup_profile(str(tmp_path / "nope.pdf"), "PM")["ok"]


def test_resume_resource_before_setup():
    assert "setup_profile" in mcp_server.resume_profile()


def test_get_pending_leads_tool():
    with db.open_db() as conn:
        _add(conn)
    out = mcp_server.get_pending_leads(5)
    assert out["count"] == 1 and "10-minute" in out["copy_rules"]


def test_draft_flow_creates_draft_and_updates_status(gmail):
    with db.open_db() as conn:
        lead = _add(conn)
    out = mcp_server.save_and_draft_email(lead, "asha@voltloop.io", "battery swap idea", GOOD_BODY)
    assert out["action"] == "draft_created" and len(gmail.drafts_created) == 1
    with db.open_db() as conn:
        assert db.get_lead(conn, lead)["status"] == "drafted"


def test_draft_flow_blocks_rule_violations_and_bad_input(gmail):
    with db.open_db() as conn:
        lead = _add(conn)
    bad = mcp_server.save_and_draft_email(lead, "asha@voltloop.io", "s", "I'm passionate about synergy")
    assert not bad["ok"] and bad["violations"]
    assert not mcp_server.save_and_draft_email(lead, "not-an-email", "s", GOOD_BODY)["ok"]
    assert not mcp_server.save_and_draft_email(999, "a@b.io", "s", GOOD_BODY)["ok"]
    assert gmail.drafts_created == [] and gmail.sent == []


def test_send_immediately_and_daily_cap(gmail, monkeypatch):
    with db.open_db() as conn:
        a, b = _add(conn), _add(conn, "Second", "x@second.io")
    assert mcp_server.save_and_draft_email(a, "asha@voltloop.io", "s", GOOD_BODY, send_immediately=True)["action"] == "sent"
    monkeypatch.setenv("MAX_SENDS_PER_DAY", "1")
    capped = mcp_server.save_and_draft_email(b, "x@second.io", "s", GOOD_BODY, send_immediately=True)
    assert not capped["ok"] and "cap" in capped["error"]
    with db.open_db() as conn:
        assert db.get_lead(conn, a)["status"] == "sent" and db.get_lead(conn, b)["status"] == "pending"


def test_cannot_contact_same_lead_twice(gmail):
    with db.open_db() as conn:
        lead = _add(conn)
    mcp_server.save_and_draft_email(lead, "asha@voltloop.io", "s", GOOD_BODY, send_immediately=True)
    again = mcp_server.save_and_draft_email(lead, "asha@voltloop.io", "s", GOOD_BODY, send_immediately=True)
    assert not again["ok"]


def _sent_lead(gmail, hours_ago=100):
    with db.open_db() as conn:
        lead = _add(conn)
    sent = mcp_server.save_and_draft_email(lead, "asha@voltloop.io", "idea", GOOD_BODY, send_immediately=True)
    old = (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat(timespec="seconds")
    with db.open_db() as conn:
        conn.execute("UPDATE outreach SET sent_at = ?", (old,))
    return lead, sent["gmail_thread_id"]


def test_followup_candidates_then_send_followup_once(gmail):
    lead, thread = _sent_lead(gmail)
    gmail.thread_data[thread] = _thread("me@example.com")
    cands = mcp_server.get_followup_candidates(72)
    assert cands["count"] == 1 and cands["candidates"][0]["thread_id"] == thread
    bump = "Quick bump on my note about Voltloop. Still happy to chat for 10 minutes."
    assert mcp_server.save_and_draft_email(lead, "asha@voltloop.io", "Re: idea", bump, True, thread)["action"] == "followup_sent"
    assert mcp_server.get_followup_candidates(72)["count"] == 0
    again = mcp_server.save_and_draft_email(lead, "asha@voltloop.io", "Re: idea", bump, True, thread)
    assert not again["ok"]


def test_followup_requires_send_immediately(gmail):
    lead, thread = _sent_lead(gmail)
    out = mcp_server.save_and_draft_email(lead, "asha@voltloop.io", "Re: idea", "Quick bump.", False, thread)
    assert not out["ok"]


def test_followup_candidates_skip_and_mark_replied(gmail):
    lead, thread = _sent_lead(gmail)
    gmail.thread_data[thread] = _thread("me@example.com", "Asha <asha@voltloop.io>")
    out = mcp_server.get_followup_candidates(72)
    assert out["count"] == 0 and out["newly_detected_replies"] == 1
    with db.open_db() as conn:
        assert db.get_lead(conn, lead)["status"] == "replied"


def test_stats_tool_matches_db(gmail):
    _sent_lead(gmail)
    stats = mcp_server.get_outreach_stats()
    assert stats["emails_sent"] == 1 and stats["total_leads"] == 1


# -------------------------------------------------------------------- worker

def test_worker_run_without_gmail_auth_still_hunts(monkeypatch):
    monkeypatch.setattr(scraper, "hunt", lambda conn, limit: scraper.HuntResult(new_leads=[{"id": 1}], candidates=3))

    def no_auth(interactive=True):
        raise GmailAuthError("not authorised")

    monkeypatch.setattr(gmail_service, "get_service", no_auth)
    assert worker.run(5) == {"new_leads": 1, "replies": None}


def test_worker_syncs_replies(gmail, monkeypatch):
    lead, thread = _sent_lead(gmail)
    gmail.thread_data[thread] = _thread("me@example.com", "f@x.io")
    monkeypatch.setattr(scraper, "hunt", lambda conn, limit: scraper.HuntResult())
    assert worker.run(5)["replies"] == 1
    with db.open_db() as conn:
        assert db.get_lead(conn, lead)["status"] == "replied"
