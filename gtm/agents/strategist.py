"""Campaign Strategist: decides which campaigns to run next and writes their briefs."""

from __future__ import annotations

from gtm.agents.base import block, skill
from gtm.config import Settings
from gtm.llm import LLM
from gtm.schemas import BusinessBrain, CampaignBrief, CampaignICP, CampaignPlan, GeneralICP, WidenedSearch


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
                   lead_pools: list[dict] | None = None, lead_source: str = "",
                   capacity: dict | None = None, linkedin: bool = False, channels: list[str] | None = None,
                   setup: str = "") -> CampaignPlan:
    """`channels`: the channels the client can run (gtm/setup.py); plans use only these."""
    channels = channels or (["email", "email+linkedin"] if linkedin else ["email"])
    if channels == ["linkedin"]:
        channel_text = ("Only LinkedIn is connected (no email account): set channels to 'linkedin' for every "
                        "campaign. The emails are not written; the campaign runs on LinkedIn invites and messages.")
    elif "linkedin" in channels:
        channel_text = ("The client has a connected LinkedIn account and an email account. Choose 'email+linkedin' "
                        "for a persona active on LinkedIn, 'linkedin' for one who lives on LinkedIn and rarely "
                        "answers cold email, otherwise 'email'.")
    else:
        channel_text = "Only email is connected: set channels to 'email'."
    prompt = "\n\n".join([
        block("business_brain", brain),
        block("general_icp", general_icp),
        block("existing_campaigns", existing or "None yet."),
        block("learnings_from_past_campaigns", learnings or "None yet: this is the first round."),
        block("lead_pools", lead_pools or "None yet."),
        block("lead_source", SOURCE_LIMITS.get(lead_source, lead_source or "unknown")),
        block("sending_capacity", capacity or "Unknown: no Instantly inboxes read yet."),
        *([block("guidance_from_the_account_lead", guidance)] if guidance.strip() else []),
        *([block("linkedin_accounts", channel_text)] if "linkedin" in channels or "email+linkedin" in channels
          else []),
        block("channels_available", {"allowed": channels, "set_up": setup or "unknown", "note": channel_text}),
        f"Plan up to {how_many} new campaign(s), best first. Do not repeat or overlap an existing campaign.",
    ])
    return llm.structured(system=skill("campaign_strategist"), prompt=prompt,
                          schema=CampaignPlan, effort=settings.effort["strategist"])


def widen_search(llm: LLM, settings: Settings, brain: BusinessBrain, icp: CampaignICP, brief: CampaignBrief, *,
                 funnel: dict, widen_options: list[str], round_no: int, lead_source: str = "") -> WidenedSearch:
    """The campaign's search ran out before it had enough people: widen the same campaign (same persona,
    same offer) instead of planning a new one."""
    prompt = "\n\n".join([
        block("business_brain", brain),
        block("campaign_icp", icp),
        block("campaign_brief", brief),
        block("funnel_so_far", funnel),
        block("widen_options_from_the_plan", widen_options or "None given."),
        block("lead_source", SOURCE_LIMITS.get(lead_source, lead_source or "unknown")),
        (f"This campaign's search ran out (widening round {round_no}). Follow 'Widening a campaign' in your "
         "instructions: return new search filters for the SAME persona and offer that find more people like "
         "the ones who fit, nearest step first."),
    ])
    return llm.structured(system=skill("campaign_strategist"), prompt=prompt,
                          schema=WidenedSearch, effort=settings.effort["strategist"])
