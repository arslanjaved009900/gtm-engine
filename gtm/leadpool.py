"""Lead pool and funnel reports: what each campaign's search turned up, and the people it left out.

Most people a search finds are not a fit for the campaign that searched for them, but many are
a fit for some other campaign: a VP of Sales found while looking for founders, a distributor found
while looking for brands. The search already paid for them. This module groups those left-out
people into reusable pools the Campaign Strategist can plan a campaign from, at no new search cost,
and sums up each campaign's funnel so the Strategist can tell a supply problem from a message one.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from gtm.leads import Lead, LeadStore

MIN_POOL = 10              # smaller groups are not worth a campaign of their own
MAX_POOLS = 8
PASSED = ("qualified", "researched", "uploaded")
MOVED = "moved to "
# Reasons that make a person unusable for any campaign: a dead or shared email, a do-not-contact
# rule, or someone who is already a customer or a competitor.
NEVER_REUSE = re.compile(r"competitor|customer|client of|do not contact|unsubscrib|suppress|blocklist|"
                         r"opted out|bounced|current vendor|existing partner", re.I)


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def reason_group(reason: str) -> str:
    """A stable, readable group for a reject reason, e.g. 'below the fit bar' or 'pure distributor'."""
    r = reason.strip()
    if r.startswith("fit score"):
        return "below the fit bar"
    if r.startswith("disqualified:"):
        r = r.split(":", 1)[1]
    elif r.startswith("research:"):
        return "ruled out by research"
    r = re.sub(r"\s*\([^)]*\)", "", r)            # details in brackets vary per lead: not part of the group
    r = re.sub(r"\s+", " ", r).strip().strip(".").lower()
    return r[:80] or "other"


def reusable(lead: Lead) -> bool:
    """Left out for a reason that says 'wrong campaign', not 'never email this person'."""
    r = lead.reject_reason
    if lead.status != "rejected" or MOVED in r or NEVER_REUSE.search(r):
        return False
    if not (r.startswith("fit score") or r.startswith("disqualified:") or r.startswith("research:")):
        return False                       # email, duplicate, suppression and cap rejects
    return lead.verification in ("", "verified", "catch_all")


def pool_id(campaign: str, group: str) -> str:
    return f"{campaign[:40]}-{hashlib.sha1(f'{campaign}|{group}'.encode()).hexdigest()[:6]}"


def _top(values, n: int = 5) -> list[str]:
    return [f"{v} ({c})" for v, c in Counter(v for v in values if v).most_common(n)]


def _campaign_dirs(client_dir: Path) -> list[Path]:
    root = client_dir / "campaigns"
    return [d for d in sorted(root.iterdir()) if d.is_dir()] if root.exists() else []


def lead_pools(client_dir: Path) -> list[dict]:
    """Reusable groups of left-out people across every campaign, largest first."""
    pools = []
    for d in _campaign_dirs(client_dir):
        groups: dict[str, list[Lead]] = {}
        for lead in LeadStore(d).load():
            if reusable(lead):
                groups.setdefault(reason_group(lead.reject_reason), []).append(lead)
        for group, leads in groups.items():
            if len(leads) < MIN_POOL:
                continue
            info = [lead.company_info for lead in leads]
            pools.append({
                "pool_id": pool_id(d.name, group), "source_campaign": d.name, "left_out_because": group,
                "people": len(leads),
                "with_verified_email": sum(1 for lead in leads if lead.email and lead.verification),
                "top_titles": _top(lead.title for lead in leads),
                "top_industries": _top(i.get("industry", "") for i in info),
                "headcounts": _top((i.get("employees", "") for i in info), 4),
                "countries": _top(i.get("hq_country", "") or lead.location.split(",")[-1].strip()
                                  for i, lead in zip(info, leads)),
                "sample_companies": list(dict.fromkeys(lead.company_name for lead in leads if lead.company_name))[:6],
            })
    return sorted(pools, key=lambda p: -p["people"])[:MAX_POOLS]


def pool_members(client_dir: Path, pid: str) -> tuple[str, list[Lead]]:
    """(source campaign, the people in pool `pid`), or ('', []) if it no longer exists."""
    for d in _campaign_dirs(client_dir):
        leads = [lead for lead in LeadStore(d).load() if reusable(lead)
                 and pool_id(d.name, reason_group(lead.reject_reason)) == pid]
        if leads:
            return d.name, leads
    return "", []


def seed_from_pool(client_dir: Path, pid: str, campaign: str) -> int:
    """Copy the pool's people into `campaign` for a fresh look, and mark them moved in their source
    campaign so no other campaign takes them too. People with a checked email skip the lookup."""
    source, members = pool_members(client_dir, pid)
    if not members:
        return 0
    target = LeadStore(client_dir / "campaigns" / campaign)
    have = {lead.key for lead in target.load()}
    seeded = []
    for lead in members:
        if lead.key in have:
            continue
        fresh = lead.model_copy(deep=True)
        fresh.fit_score, fresh.fit_reasons, fresh.reject_reason = None, [], ""
        fresh.variables, fresh.variable_sources, fresh.fallback_variables = {}, {}, []
        fresh.move("verified" if fresh.email and fresh.verification in ("verified", "catch_all") else "found")
        if fresh.status == "found":
            fresh.email, fresh.email_source, fresh.verification = "", "", ""
        seeded.append(fresh)
    target.save([*target.load(), *seeded])
    # The pool is the whole list: no new search, so the run costs only the scoring and email lookups.
    target.save_state({**target.state(), "exhausted": True, "from_pool": pid, "pool_source": source})
    keys = {lead.key for lead in seeded}
    src = LeadStore(client_dir / "campaigns" / source)
    leads = src.load()
    for lead in leads:
        if lead.key in keys:
            lead.reject_reason = f"{lead.reject_reason} ({MOVED}{campaign})"[:300]
    src.save(leads)
    return len(seeded)


def funnel(campaign_dir: Path) -> dict:
    """How far the campaign's people got, and the most common reasons they were left out."""
    store = LeadStore(campaign_dir)
    leads, state = store.load(), store.state()
    scored = [lead for lead in leads if lead.fit_score is not None]
    passed = [lead for lead in leads if lead.status in PASSED or lead.reject_reason.startswith("research:")]
    drops = Counter(reason_group(lead.reject_reason) for lead in leads if lead.status == "rejected")
    return {
        "found": len(leads),
        "with_email": sum(1 for lead in leads if lead.email),
        "scored": len(scored),
        "fit": len(passed),
        "fit_rate": round(len(passed) / len(scored), 3) if scored else None,
        "uploaded": sum(1 for lead in leads if lead.status == "uploaded"),
        "top_drop_reasons": [f"{r} ({c})" for r, c in drops.most_common(5)],
        "search_exhausted": bool(state.get("exhausted")),
        "from_pool": state.get("from_pool", ""),
    }
