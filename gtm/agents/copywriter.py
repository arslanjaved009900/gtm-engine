"""Copywriter: writes the sequence, and revises it against a critique."""

from __future__ import annotations

from gtm.agents.base import block, skill
from gtm.config import Settings
from gtm.llm import LLM
from gtm.schemas import BusinessBrain, CampaignBrief, CampaignICP, Critique, CritiqueIssue, LinkedInCopy, Sequence


def write_sequence(llm: LLM, settings: Settings, brain: BusinessBrain, campaign_icp: CampaignICP,
                   brief: CampaignBrief, previous: Sequence | None = None,
                   critique: Critique | None = None) -> Sequence:
    parts = [
        block("business_brain", brain),
        block("campaign_icp", campaign_icp),
        block("campaign_brief", brief),
    ]
    if previous and critique:
        parts += [
            block("previous_draft", previous),
            block("critique", critique),
            "Revise the previous draft. Fix every issue with severity 'block'; address the warnings "
            "unless that would make the email worse, and explain any you keep in notes_for_reviewer.",
        ]
    else:
        parts.append(
            f"Write the sequence for campaign '{brief.name}'. Sender: {brain.sender_persona.name}, "
            f"{brain.sender_persona.title}. CTA type: {brief.cta_type}."
        )
    return llm.structured(system=skill("copywriter"), prompt="\n\n".join(parts),
                          schema=Sequence, effort=settings.effort["copywriter"])


def write_linkedin(llm: LLM, settings: Settings, brain: BusinessBrain, campaign_icp: CampaignICP,
                   brief: CampaignBrief, seq: Sequence, previous: LinkedInCopy | None = None,
                   issues: list[CritiqueIssue] | None = None) -> LinkedInCopy:
    """The LinkedIn invitation note and two messages, in the same voice and on the same proof as the emails."""
    parts = [
        block("business_brain", brain),
        block("campaign_icp", campaign_icp),
        block("campaign_brief", brief),
        block("email_sequence", seq),
    ]
    if previous and issues:
        parts += [block("previous_draft", previous),
                  block("problems", [i.model_dump() for i in issues]),
                  "Revise the previous draft and fix every problem with severity 'block'."]
    else:
        parts.append(f"Write the LinkedIn steps for campaign '{brief.name}', sent from the LinkedIn account of a "
                     f"person at {brain.company_name}.")
    return llm.structured(system=skill("linkedin_copywriter"), prompt="\n\n".join(parts),
                          schema=LinkedInCopy, effort=settings.effort["copywriter"])
