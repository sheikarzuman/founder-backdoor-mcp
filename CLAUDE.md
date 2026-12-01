# CLAUDE.md: founder-backdoor-mcp

MCP server + overnight worker. **No LLM calls anywhere in this repo**: the host LLM (Claude) writes copy.
Python 3.11+, FastMCP (`mcp[cli]`), SQLite, Gmail API.

## Layout & module boundaries
| File | Responsibility | May import |
|---|---|---|
| `src/config.py` | Settings from env/.env; paths resolve against repo root | none |
| `src/db.py` | SQLite schema + CRUD (dicts out, SQL in) | config |
| `src/copy_rules.py` | Server-side copy validation, `EMAIL_RE` | none |
| `src/resume.py` | PDF/txt -> text | none |
| `src/gmail_service.py` | OAuth, `create_draft`, `send_email`, `check_thread_replies`; takes injectable `service` | config |
| `src/scraper.py` | RSS + HN parsing, MX check, `hunt()`, `import_csv()` | db, copy_rules |
| `src/mcp_server.py` | FastMCP tools/resource: orchestration only | everything above |
| `src/worker.py` | cron/launchd entry: hunt + reply sync, never interactive | db, scraper, gmail_service |

Rules: never `print()` in `mcp_server.py` (stdout is the stdio protocol). Network and Gmail are always injectable
(`client=`, `mx_check=`, `service=` / monkeypatch `gmail_service.get_service`).

## Database (`backdoor.db`)
- `leads(id, company_name, founder_name, founder_role, email, hook, source_url, mx_valid, status, created_at)`: status in `pending|drafted|sent|replied|skipped`; dedupe on lower(company) or lower(email).
- `outreach(id, lead_id, subject, body, gmail_draft_id, gmail_thread_id, sent_at, followup_sent)`: a follow-up is its own row with `followup_sent=1`; the original row is flagged too.
- `config(key, value)`: `resume_path`, `target_roles`, `user_name`.

## MCP surface
Resource `resume://profile`. Tools: `setup_profile`, `hunt_new_leads`, `get_pending_leads`, `import_leads_csv`,
`save_and_draft_email` (draft by default; `thread_id` + `send_immediately=true` = in-thread follow-up),
`get_followup_candidates`, `get_outreach_stats`. Tool docstrings/type hints ARE the schema Claude sees: keep them accurate.

## Invariants
- Drafts are the default; sends are capped by `MAX_SENDS_PER_DAY`.
- Copy guardrails (`copy_rules.validate_copy`) run server-side on every save/send.
- Leads are stored only with an evidenced domain + MX. Never guess a domain from a company name.
- `token.json` is 0600; `.env`, `credentials.json`, `token.json`, `backdoor.db` are git-ignored.

## Commands
```bash
python3 -m venv venv && source venv/bin/activate && pip install -r requirements.txt
pytest                                   # all tests are offline (mock transport, fake Gmail)
python scripts/seed_leads.py             # 5 fictional leads
python -m src.worker --limit 5           # one overnight pass
mcp dev src/mcp_server.py                # MCP Inspector
claude mcp add founder-backdoor -- "$(pwd)/venv/bin/python" "$(pwd)/src/mcp_server.py"
```
