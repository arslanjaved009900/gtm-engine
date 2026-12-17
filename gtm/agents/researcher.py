"""Account Researcher (web research per company) and Personalizer (per-lead variables)."""

from __future__ import annotations

import re

from gtm.agents.base import block, company_block, skill
from gtm.checks import BANNED_PHRASES, URL_RE, _contains
from gtm.config import Settings
from gtm.leads import Lead
from gtm.llm import LLM
from gtm.schemas import (BusinessBrain, CampaignICP, LeadVariables, Personalization,
                         PersonalizationVariable)

NOTHING_FOUND = "NOTHING FOUND"
MAX_VALUE_WORDS = 30
FLATTERY = ("impressive", "love what", "amazing", "incredible", "congrats", "congratulations")


def research_account(llm: LLM, settings: Settings, lead: Lead, icp: CampaignICP, brain: BusinessBrain) -> str:
    prompt = "\n\n".join([
        block("company", {"name": lead.company_name, "domain": lead.company_domain, **lead.company_info}),
        block("campaign", {"trigger": icp.trigger.model_dump(), "angle": icp.angle_hypothesis,
                           "pains": icp.pains_addressed, "persona": icp.persona_titles}),
        block("seller", brain.one_liner),
        f"Research {lead.company_name} ({lead.company_domain}).",
    ])
    return llm.research(system=skill("account_researcher"), prompt=prompt, effort=settings.effort["account_research"],
                        task="account_research")


def personalize(llm: LLM, settings: Settings, leads: list[Lead], notes: str,
                variables: list[PersonalizationVariable], icp: CampaignICP, company=None) -> Personalization:
    from gtm.signals import signal_line
    rows = []
    for lead in leads:
        row = {"key": lead.key, "first_name": lead.first_name, "title": lead.title, "company": lead.company_name}
        if lead.signal and signal_line(lead):
            row["linkedin_signal"] = {"what_they_did": lead.signal.get("text", ""),
                                      "first_line_already_says": signal_line(lead)}
        rows.append(row)
    has_signal = any("linkedin_signal" in r for r in rows)
    prompt = "\n\n".join([
        block("variables", [v.model_dump() for v in variables]),
        block("campaign", {"trigger": icp.trigger.name, "angle": icp.angle_hypothesis}),
        *company_block(company),
        block("research_notes", notes or NOTHING_FOUND),
        block("leads", rows),
        *(["A lead's linkedin_signal is what the engine saw them do on LinkedIn, and it is true. The email "
           "already opens with first_line_already_says, so do not repeat it, and never add anything about what "
           "a post or comment said: only the words given here are known."] if has_signal else []),
        f"Fill every variable for each of the {len(leads)} leads.",
    ])
    return llm.structured(system=skill("personalizer"), prompt=prompt, schema=Personalization,
                          effort=settings.effort["personalizer"])


def value_problem(value: str) -> str:
    """Return why a generated value is unsafe to send, or '' if it is fine."""
    if not value.strip():
        return "empty"
    if len(value.split()) > MAX_VALUE_WORDS:
        return "too long"
    if URL_RE.search(value) or "{{" in value or "}}" in value:
        return "link or placeholder"
    if "!" in value:
        return "exclamation"
    if any(_contains(value, p) for p in BANNED_PHRASES + list(FLATTERY)):
        return "banned phrase or flattery"
    if re.search(r"\b(I|we) (noticed|saw|researched|came across)\b.*\b(your|you)\b.*\b(profile|linkedin)\b",
                 value, re.I):
        return "mentions research"
    return ""


def apply_values(lead: Lead, result: LeadVariables | None,
                 variables: list[PersonalizationVariable]) -> list[str]:
    """Write checked values onto the lead; anything missing or unsafe falls back. Returns problems."""
    given = {v.name: v for v in (result.values if result else [])}
    problems = []
    lead.variables, lead.variable_sources, lead.fallback_variables = {}, {}, []
    for var in variables:
        v = given.get(var.name)
        problem = "missing" if v is None else ("" if v.used_fallback else value_problem(v.value))
        if v is None or v.used_fallback or problem or not v.source_url:
            if problem:
                problems.append(f"{lead.key} {var.name}: {problem}")
            lead.variables[var.name] = var.fallback
            lead.fallback_variables.append(var.name)
        else:
            lead.variables[var.name] = v.value.strip()
            lead.variable_sources[var.name] = v.source_url
    return problems
