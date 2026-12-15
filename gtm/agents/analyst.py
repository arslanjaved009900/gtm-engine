"""Performance Analyst: turns campaign results into decisions and learnings."""

from __future__ import annotations

from gtm.agents.base import block, skill
from gtm.config import Settings
from gtm.llm import LLM
from gtm.schemas import PerformanceReport


def analyze(llm: LLM, settings: Settings, campaigns: list[dict], previous_learnings: list[str]) -> PerformanceReport:
    prompt = "\n\n".join([
        block("campaign_results", campaigns),
        block("previous_learnings", previous_learnings or "None yet."),
        "Judge each campaign and write the learnings. Keep earlier learnings that still hold.",
    ])
    return llm.structured(system=skill("performance_analyst"), prompt=prompt,
                          schema=PerformanceReport, effort=settings.effort["analyst"])
