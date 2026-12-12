"""Intake Analyst: intake form + documents + website research -> BusinessBrain."""

from __future__ import annotations

import logging

from gtm.agents.base import block, skill
from gtm.config import Settings
from gtm.llm import LLM
from gtm.schemas import BusinessBrain

log = logging.getLogger(__name__)


def research_website(llm: LLM, settings: Settings, intake: dict) -> str:
    company = intake.get("company", {}) or {}
    website = company.get("website") or ""
    if not website:
        return ""
    competitors = intake.get("competition", {}).get("main_competitors") or []
    prompt = (
        f"Research this company for outbound positioning.\n\n"
        f"Company: {company.get('name', 'unknown')}\nWebsite: {website}\n"
        f"Competitors the client named: {', '.join(competitors) or 'none given'}\n\n"
        "Start by fetching the website above."
    )
    log.info("Researching %s", website)
    return llm.research(system=skill("intake_research"), prompt=prompt,
                        effort=settings.effort["intake_research"])


def build_brain(llm: LLM, settings: Settings, intake: dict,
                documents: list[tuple[str, str]], research_notes: str) -> BusinessBrain:
    parts = [block("intake_answers", intake)]
    for name, text in documents:
        parts.append(block(f'document name="{name}"', text))
    if research_notes:
        parts.append(block("website_research", research_notes))
    parts.append(
        "Build the business brain for this client from the material above. "
        "Use only facts that appear in it; route every gap to open_questions."
    )
    return llm.structured(system=skill("intake_analyst"), prompt="\n\n".join(parts),
                          schema=BusinessBrain, effort=settings.effort["intake"])
