"""Campaign Strategist: decides which campaigns to run next and writes their briefs."""

from __future__ import annotations

from gtm.agents.base import block, skill
from gtm.config import Settings
from gtm.llm import LLM
from gtm.schemas import BusinessBrain, CampaignPlan, GeneralICP


def plan_campaigns(llm: LLM, settings: Settings, brain: BusinessBrain, general_icp: GeneralICP, *,
                   existing: list[dict], learnings: list[str], how_many: int, guidance: str = "") -> CampaignPlan:
    prompt = "\n\n".join([
        block("business_brain", brain),
        block("general_icp", general_icp),
        block("existing_campaigns", existing or "None yet."),
        block("learnings_from_past_campaigns", learnings or "None yet: this is the first round."),
        *([block("guidance_from_the_account_lead", guidance)] if guidance.strip() else []),
        f"Plan up to {how_many} new campaign(s), best first. Do not repeat or overlap an existing campaign.",
    ])
    return llm.structured(system=skill("campaign_strategist"), prompt=prompt,
                          schema=CampaignPlan, effort=settings.effort["strategist"])
