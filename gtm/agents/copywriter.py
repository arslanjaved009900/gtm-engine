"""Copywriter: writes the sequence, and revises it against a critique."""

from __future__ import annotations

from gtm.agents.base import block, skill
from gtm.config import Settings
from gtm.llm import LLM
from gtm.schemas import BusinessBrain, CampaignBrief, CampaignICP, Critique, Sequence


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
