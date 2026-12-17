"""Campaign Strategist: decides which campaigns to run next and writes their briefs."""

from __future__ import annotations

from gtm.agents.base import block, skill
from gtm.config import Settings
from gtm.llm import LLM
from gtm.schemas import BusinessBrain, CampaignPlan, GeneralICP


# What each people source can filter on. The Strategist plans slices the source can actually find.
SOURCE_LIMITS = {
    "treg": "Treg people search filters only on job title, keywords and location. Industry, headcount, "
            "HQ country, funding and open jobs are looked up per company AFTER the search and used for "
            "scoring, so a slice defined mainly by company facts returns few fits per search. Anchor each "
            "campaign on the titles and keywords the segment itself uses (e.g. 'Founder' + 'SaaS').",
    "apollo": "Apollo people search filters on title, seniority, industry, employee range, location, "
              "technologies and job postings.",
}


def plan_campaigns(llm: LLM, settings: Settings, brain: BusinessBrain, general_icp: GeneralICP, *,
                   existing: list[dict], learnings: list[str], how_many: int, guidance: str = "",
                   lead_pools: list[dict] | None = None, lead_source: str = "", linkedin: bool = False) -> CampaignPlan:
    prompt = "\n\n".join([
        block("business_brain", brain),
        block("general_icp", general_icp),
        block("existing_campaigns", existing or "None yet."),
        block("learnings_from_past_campaigns", learnings or "None yet: this is the first round."),
        block("lead_pools", lead_pools or "None yet."),
        block("lead_source", SOURCE_LIMITS.get(lead_source, lead_source or "unknown")),
        *([block("guidance_from_the_account_lead", guidance)] if guidance.strip() else []),
        *([block("linkedin_accounts", "The client has a connected LinkedIn account. You may set channels to "
                                      "'email+linkedin' for a campaign whose persona is active on LinkedIn; "
                                      "otherwise keep 'email'.")] if linkedin else []),
        f"Plan up to {how_many} new campaign(s), best first. Do not repeat or overlap an existing campaign.",
    ])
    return llm.structured(system=skill("campaign_strategist"), prompt=prompt,
                          schema=CampaignPlan, effort=settings.effort["strategist"])
