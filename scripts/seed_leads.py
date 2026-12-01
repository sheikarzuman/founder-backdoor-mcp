"""Seed 5 fictional startup leads: `python scripts/seed_leads.py`.

Addresses use the reserved `.example` TLD so nothing real can ever be emailed.
Drafts created from these leads will fail to deliver by design; use them to
test the Claude workflow end to end, then `hunt_new_leads` for real ones.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src import db  # noqa: E402

SAMPLE_LEADS = [
    dict(company_name="Voltloop", founder_name="Asha Rao", founder_role="CEO",
         email="asha@voltloop.example",
         hook="Raised a $4M seed to build battery-swap networks for electric three-wheelers"),
    dict(company_name="LedgerLeaf", founder_name="Marcus Bell", founder_role="Co-founder",
         email="marcus@ledgerleaf.example",
         hook="Launched an AP-automation tool for small manufacturers after a $2.5M pre-seed"),
    dict(company_name="Kitepath", founder_name="Priya Nair", founder_role="Founder",
         email="founders@kitepath.example",
         hook="Closed a $6M Series A to expand AI-driven route planning for regional logistics"),
    dict(company_name="Sproutwise", founder_name=None, founder_role=None,
         email="founders@sproutwise.example",
         hook="Hiring a founding product analyst on HN 'Who is hiring?' for its farm-data dashboard"),
    dict(company_name="Quillbase", founder_name="Tom Okafor", founder_role="CTO",
         email="tom@quillbase.example",
         hook="Shipped an open-source observability SDK; backed by a $3M seed led by a climate-tech fund"),
]


def seed() -> int:
    """Insert the sample leads; returns how many were new."""
    added = 0
    with db.open_db() as conn:
        for lead in SAMPLE_LEADS:
            if db.add_lead(conn, source_url="seed", mx_valid=True, **lead) is not None:
                added += 1
    return added


if __name__ == "__main__":
    print(f"Seeded {seed()} new leads ({len(SAMPLE_LEADS)} total samples) into the configured database.")
