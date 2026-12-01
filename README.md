# founder-backdoor-mcp

**An MCP server that turns Claude into your personal overnight career agent.**

Stop applying into the ATS black hole. While you sleep, a tiny worker finds freshly funded startups and
hiring threads and verifies they can receive mail. When you wake up, you tell Claude *"Run my morning
founder outreach"*. Claude reads your resume, drafts sub-85-word pitches, and saves them as **Gmail Drafts**
(or sends them after you say yes).

- **No LLM API key, no SaaS.** Claude (your existing subscription) does the research matching and writing.
- **Local-first.** SQLite file, your Gmail OAuth token, nothing hosted.
- **Human in the loop.** Drafts by default; sending needs your explicit approval; daily send cap built in.

```
overnight (cron/launchd)                       morning (Claude Code / Desktop / Cursor)
Scrape RSS + HN  ->  MX check  ->  SQLite  ->  Claude reads resume://profile
                                               -> get_pending_leads -> drafts <85-word pitches
                                               -> you approve -> Gmail Draft / Send
                                               -> 72h later: get_followup_candidates -> 2-sentence bump
```

## Setup (5 minutes)

```bash
git clone <your-fork-url> founder-backdoor-mcp && cd founder-backdoor-mcp
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
pytest            # everything should pass
```

### Gmail OAuth credentials
1. [Google Cloud Console](https://console.cloud.google.com/) -> new project -> enable **Gmail API**.
2. OAuth consent screen: External, add yourself as a **test user**.
3. Credentials -> Create OAuth client ID -> **Desktop app** -> download JSON, save as `credentials.json` in the repo root.
4. The first `setup_profile` call opens a browser once and writes `token.json` (mode 0600). Scopes: compose (drafts/send) and readonly (reply detection).

### Register with Claude Code
```bash
claude mcp add founder-backdoor -- "$(pwd)/venv/bin/python" "$(pwd)/src/mcp_server.py"
```
Add `-s user` to make it available in every project. Then, in Claude Code:
> Run my morning founder outreach   *(or `/founder-backdoor`)*

To make the skill available everywhere: `cp -r .claude/skills/founder-backdoor ~/.claude/skills/`.
First time, tell Claude: *"Set up my profile with ~/path/resume.pdf, target roles: Product Manager, Business Analyst."*

### Register with Claude Desktop
Edit `~/Library/Application Support/Claude/claude_desktop_config.json`:
```json
{
  "mcpServers": {
    "founder-backdoor": {
      "command": "/ABSOLUTE/PATH/founder-backdoor-mcp/venv/bin/python",
      "args": ["/ABSOLUTE/PATH/founder-backdoor-mcp/src/mcp_server.py"]
    }
  }
}
```
Restart Claude Desktop. (Cursor uses the same `mcpServers` shape in `~/.cursor/mcp.json`.) Claude Desktop has no
skills folder, so paste the contents of `SKILL.md` into a Project's instructions.

## Overnight worker

`python -m src.worker` hunts leads and syncs reply status. It never opens a browser: authorise Gmail first via `setup_profile`.

**cron** (3:00 am daily):
```cron
0 3 * * * cd /ABS/PATH/founder-backdoor-mcp && ./venv/bin/python -m src.worker
```

**macOS launchd** — save as `~/Library/LaunchAgents/com.founderbackdoor.worker.plist`, then
`launchctl load ~/Library/LaunchAgents/com.founderbackdoor.worker.plist`:
```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.founderbackdoor.worker</string>
  <key>ProgramArguments</key><array>
    <string>/ABS/PATH/founder-backdoor-mcp/venv/bin/python</string><string>-m</string><string>src.worker</string>
  </array>
  <key>WorkingDirectory</key><string>/ABS/PATH/founder-backdoor-mcp</string>
  <key>StartCalendarInterval</key><dict><key>Hour</key><integer>3</integer><key>Minute</key><integer>0</integer></dict>
</dict></plist>
```
> macOS blocks background jobs from reading `~/Downloads`, `~/Documents` and `~/Desktop`. Keep the repo elsewhere (e.g. `~/code`) or grant `python` Full Disk Access. Logs go to `worker.log`.

## How leads are found (and what to expect)
Sources: Inc42, YourStory, TechCrunch RSS, and the latest Hacker News "Who is hiring?" thread. **No LLM runs overnight**, so
extraction is rule-based and deliberately conservative: a lead is stored only if its domain is evidenced (an outbound link or a
contact email in the article/post) **and** the domain has MX records. Domains are never guessed from a company name.
Expect a handful of leads per night, not hundreds. Addresses like `founders@domain` are guesses at a mailbox on a real domain;
the skill tells you when a lead has one. Respect local anti-spam law (CAN-SPAM, GDPR/PECR) when contacting people.

## MCP surface
| Tool | Purpose |
|---|---|
| `setup_profile(resume_pdf_path, target_roles, user_name="")` | Validate resume, save config, run Gmail OAuth if needed |
| `hunt_new_leads(limit=10)` | Scrape now, return new leads |
| `get_pending_leads(limit=5)` | Uncontacted, MX-verified leads + copy rules |
| `import_leads_csv(csv_path)` | Bulk import |
| `save_and_draft_email(lead_id, to_email, subject, body, send_immediately=False, thread_id=None)` | Gmail Draft (default) or send; also sends follow-ups in-thread |
| `get_followup_candidates(hours_elapsed=72)` | Unreplied sent mail ready for a bump |
| `get_outreach_stats()` | Leads, drafts, sent, replies, reply rate |

Resource: `resume://profile`. Try it without Gmail: `python scripts/seed_leads.py` seeds 5 fictional leads (`.example` addresses).

## Pro Lead Feeds
Curated, verified weekly startup lists plug straight in. Drop a CSV and tell Claude *"import leads from ~/feeds/week-49.csv"*
(`import_leads_csv`):
```csv
company_name,founder_name,founder_role,email,hook
Voltloop,Asha Rao,CEO,asha@voltloop.io,Raised a $4M seed for battery-swap networks
```
Required columns: `company_name`, `email`. Duplicates are skipped and domains without MX are hidden. *(Placeholder: link to your paid feed here.)*

## License
MIT
