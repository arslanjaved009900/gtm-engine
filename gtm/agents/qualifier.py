"""Qualifier: scores verified leads against the campaign ICP. The model judges facts;
the code computes the score from the ICP's own weights and applies the threshold."""

from __future__ import annotations

from gtm.agents.base import block, skill
from gtm.config import Settings
from gtm.leads import Lead
from gtm.llm import LLM
from gtm.schemas import Assessments, CampaignICP, LeadAssessment


def lead_row(lead: Lead) -> dict:
    return {"key": lead.key, "name": f"{lead.first_name} {lead.last_name}".strip(), "title": lead.title,
            "seniority": lead.seniority, "location": lead.location, "company": lead.company_name,
            "domain": lead.company_domain, **lead.company_info}


def assess(llm: LLM, settings: Settings, icp: CampaignICP, leads: list[Lead],
           instructions: str = "") -> list[LeadAssessment]:
    prompt = "\n\n".join([
        *([instructions] if instructions else []),
        block("campaign_icp", icp.model_dump(include={
            "campaign_name", "segment_definition", "persona_role", "persona_titles", "trigger",
            "scoring", "disqualifiers", "perfect_fit_description"})),
        block("leads", [lead_row(lead) for lead in leads]),
        f"Assess all {len(leads)} leads.",
    ])
    result = llm.structured(system=skill("qualifier"), prompt=prompt, schema=Assessments,
                            effort=settings.effort["qualifier"])
    return result.assessments


def score(assessment: LeadAssessment, icp: CampaignICP) -> int:
    """Share of the checkable weight the lead meets, 0-100.

    Criteria the data cannot speak to (no such field at all) are left out of the base, so a
    lead is not failed for facts no source gives. At least half the total weight always stays
    in the base, so a lead with almost no data can never score high on one criterion.
    """
    weights = {c.criterion.strip().lower(): c.weight for c in icp.scoring}
    total = sum(weights.values())
    if total <= 0:
        return 0
    met_names = {c.strip().lower() for c in assessment.criteria_met}
    unknown_names = {c.strip().lower() for c in assessment.criteria_unknown} - met_names
    met = sum(w for name, w in weights.items() if name in met_names)
    unknown = sum(w for name, w in weights.items() if name in unknown_names)
    base = max(total - unknown, total / 2)
    return min(100, round(100 * met / base))
