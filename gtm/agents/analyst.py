"""Performance Analyst: turns campaign results into decisions and learnings."""

from __future__ import annotations

from gtm.agents.base import block, skill
from gtm.config import Settings
from gtm.llm import LLM
from gtm.schemas import PerformanceReport


def analyze(llm: LLM, settings: Settings, campaigns: list[dict], previous_learnings: list[str],
            rules: dict | None = None) -> PerformanceReport:
    prompt = "\n\n".join([
        block("campaign_results", campaigns),
        block("previous_learnings", previous_learnings or "None yet."),
        *([block("test_rules", rules)] if rules else []),
        "Each campaign here has reached a test checkpoint. Judge each one: pick the champion, the versions "
        "to switch off and the one element the next challenger changes, or stop it. Write the learnings and "
        "keep earlier ones that still hold.",
    ])
    return llm.structured(system=skill("performance_analyst"), prompt=prompt,
                          schema=PerformanceReport, effort=settings.effort["analyst"])
