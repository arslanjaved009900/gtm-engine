"""ICP Strategist: general ICP for the client, and a narrow ICP per campaign."""

from __future__ import annotations

from gtm.agents.base import block, skill
from gtm.config import Settings
from gtm.llm import LLM
from gtm.schemas import BusinessBrain, CampaignBrief, CampaignICP, GeneralICP


def build_general_icp(llm: LLM, settings: Settings, brain: BusinessBrain, intake: dict) -> GeneralICP:
    prompt = "\n\n".join([
        block("business_brain", brain),
        block("client_icp_answers", intake.get("ideal_customer", {}) or {}),
        "Write the general ICP for this client. Base segments on the proof points and "
        "the client's own answers; list anything you had to assume in open_questions.",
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
