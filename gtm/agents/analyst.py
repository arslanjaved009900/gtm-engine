"""Performance Analyst: turns campaign results into decisions and learnings.

Campaigns are judged on meetings: booked, held, and what each one cost (AI and lead data from the
autopilot's spend ledger). Replies are a secondary, earlier signal.
"""

from __future__ import annotations

from collections import Counter

from gtm.agents.base import block, skill
from gtm.config import Settings
from gtm.llm import LLM
from gtm.schemas import PerformanceReport

POSITIVE = ("interested", "question", "referral")


def outcomes(meetings: Counter | dict | None, spend_usd: float, reply_categories: dict[str, int]) -> dict:
    """What a campaign produced and cost, for the Analyst: meetings first, then positive replies."""
    m = meetings or {}
    booked = int(m.get("booked", 0))
    positive = sum(int(reply_categories.get(c, 0)) for c in POSITIVE)
    spend = round(float(spend_usd or 0.0), 2)
    return {"meetings_booked": booked, "meetings_held": int(m.get("held", 0)),
            "no_shows": int(m.get("no_show", 0)), "meetings_cancelled": int(m.get("cancelled", 0)),
            "positive_replies": positive, "spend_usd": spend,
            "cost_per_meeting_usd": round(spend / booked, 2) if booked else None,
            "cost_per_held_meeting_usd": round(spend / m.get("held", 0), 2) if m.get("held") else None}


def analyze(llm: LLM, settings: Settings, campaigns: list[dict], previous_learnings: list[str],
            rules: dict | None = None) -> PerformanceReport:
    prompt = "\n\n".join([
        block("campaign_results", campaigns),
        block("previous_learnings", previous_learnings or "None yet."),
        *([block("test_rules", rules)] if rules else []),
        "Each campaign here has reached a test checkpoint. Judge each one on meetings booked and held and on "
        "cost per meeting, using positive replies as the earlier, secondary signal: pick the champion, the "
        "versions to switch off and the one element the next challenger changes, or stop it. Write the "
        "learnings and keep earlier ones that still hold.",
    ])
    return llm.structured(system=skill("performance_analyst"), prompt=prompt,
                          schema=PerformanceReport, effort=settings.effort["analyst"])
