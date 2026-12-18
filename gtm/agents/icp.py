"""ICP Strategist: general ICP for the client, and a narrow ICP per campaign."""

from __future__ import annotations

from gtm.agents.base import block, skill
from gtm.config import Settings
from gtm.llm import LLM
from gtm.schemas import BusinessBrain, CampaignBrief, CampaignICP, GeneralICP


def build_general_icp(llm: LLM, settings: Settings, brain: BusinessBrain, intake: dict,
                      team_notes: str = "") -> GeneralICP:
    prompt = "\n\n".join([
        block("business_brain", brain),
        block("client_icp_answers", intake.get("ideal_customer", {}) or {}),
        *([block("team_notes", team_notes)] if team_notes.strip() else []),
        "Write the general ICP for this client. Base segments on the proof points and "
        "the client's own answers (and the team's notes, when given); list anything you had to assume in "
        "open_questions.",
    ])
    return llm.structured(system=skill("icp_strategist"), prompt=prompt,
                          schema=GeneralICP, effort=settings.effort["general_icp"])


def build_campaign_icp(llm: LLM, settings: Settings, brain: BusinessBrain,
                       general_icp: GeneralICP, brief: CampaignBrief) -> CampaignICP:
    prompt = "\n\n".join([
        block("business_brain", brain),
        block("general_icp", general_icp),
        block("campaign_brief", brief),
        "Write the campaign ICP for this brief: one segment, one persona, one trigger, one angle. "
        f"Use '{brief.name}' as campaign_name. Only cite proof ids that exist in the business brain.",
    ])
    return llm.structured(system=skill("icp_strategist"), prompt=prompt,
                          schema=CampaignICP, effort=settings.effort["campaign_icp"])


def fill_campaign_icp(llm: LLM, settings: Settings, brain: BusinessBrain, general_icp: GeneralICP | None,
                      brief: CampaignBrief, person_icp: dict, source: dict) -> CampaignICP:
    """A campaign ICP for an agent a person built in the app's Create Agent wizard. The person already chose
    who to reach (`person_icp`): the model only writes what the form does not hold (segment, persona, trigger,
    angle, pains, proof, scoring, perfect fit). The engine then puts the person's filters back in code."""
    parts = [block("business_brain", brain)]
    if general_icp is not None:
        parts.append(block("general_icp", general_icp))
    parts += [
        block("campaign_brief", brief),
        block("target_chosen_by_the_client", person_icp),
        block("where_the_target_came_from", source),
        "The client chose this target themselves in the app. Do not change who it is for: keep its job titles, "
        "seniority, industries, company size, locations, technologies and keywords exactly as given (search "
        "filters may simply copy them). Write the rest of the campaign ICP for it: one segment, one persona, one "
        "trigger, one angle, the pains, proof ids, scoring criteria and the perfect fit. Base the scoring "
        "criteria on the client's qualification rules when there are any (weights sum to 100), and list every "
        "exclusion as a disqualifier. "
        f"Use '{brief.name}' as campaign_name. Only cite proof ids that exist in the business brain.",
    ]
    return llm.structured(system=skill("icp_strategist"), prompt="\n\n".join(parts),
                          schema=CampaignICP, effort=settings.effort["campaign_icp"])
