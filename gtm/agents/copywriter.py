"""Copywriter: writes the sequence, and revises it against a critique."""

from __future__ import annotations

from gtm.agents.base import block, company_block, skill
from gtm.checks import SIGNAL_EXAMPLE
from gtm.config import Settings
from gtm.llm import LLM
from gtm.schemas import (BusinessBrain, CampaignBrief, CampaignICP, Challenger, Critique, CritiqueIssue,
                         LinkedInCopy, Sequence, Variant)

SIGNAL_RULE = (
    "This campaign's leads are found through LinkedIn signals (a comment or reaction on a post about a topic, "
    "a post by a competitor or an expert, their company hiring, a new job). Open {where} with the placeholder "
    "{{{{signal_line}}}} alone on the first line, before anything else. The engine fills it for each lead with one "
    f"plain, true sentence about that lead's signal (for example '{SIGNAL_EXAMPLE}'), or with nothing for a lead "
    "without one, so the rest must read well without it and must not repeat it. Never write anything else about "
    "what the person posted, commented on or liked: you do not know what any post said.")


def write_sequence(llm: LLM, settings: Settings, brain: BusinessBrain, campaign_icp: CampaignICP,
                   brief: CampaignBrief, previous: Sequence | None = None,
                   critique: Critique | None = None, steps: int = 0, signals: bool = False,
                   company=None) -> Sequence:
    """`steps`: the campaign's outreach steps send emails 1..steps (0: no say, 3-4 as usual). `signals`: the
    leads come from LinkedIn signals, and email 1 opens with {{signal_line}}. `company`: the client's Company
    knowledge (gtm/knowledge.py), when there is one."""
    parts = [
        block("business_brain", brain),
        *company_block(company),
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
    if steps > 3:
        parts.append(f"The campaign's outreach steps send emails 1 to {steps}: write exactly {steps} steps.")
    if signals:
        parts.append(SIGNAL_RULE.format(where="the body of email 1 (right after the greeting line)"))
    return llm.structured(system=skill("copywriter"), prompt="\n\n".join(parts),
                          schema=Sequence, effort=settings.effort["copywriter"])


def write_challenger(llm: LLM, settings: Settings, brain: BusinessBrain, campaign_icp: CampaignICP,
                     brief: CampaignBrief, seq: Sequence, champion: Variant, next_test: str, *,
                     results: dict, learnings: list[str], feedback: str = "", company=None) -> Challenger:
    """One new version to test against the champion, changing only the element `next_test` names."""
    parts = [
        block("business_brain", brain),
        *company_block(company),
        block("campaign_icp", campaign_icp),
        block("campaign_brief", brief),
        block("champion", champion),
        block("versions_tried_so_far", [{"variant_id": v.variant_id, "angle": v.angle, "tests": v.tests,
                                         "dropped": v.retired} for v in seq.variants]),
        block("test_results", results),
        block("learnings", learnings or "None yet."),
        block("next_test", next_test),
        block("personalization_variables", [v.model_dump() for v in seq.personalization_variables]),
    ]
    if feedback:
        parts.append(block("feedback_on_your_last_draft", feedback))
    parts.append(
        "Write ONE challenger version to run against the champion (see 'Writing a challenger' in your "
        "instructions). Change only the element next_test names; keep everything else as the champion has "
        f"it: the same {len(champion.steps)} steps, the same day offsets and the same placeholders. "
        f"Sender: {brain.sender_persona.name}, {brain.sender_persona.title}. CTA type: {brief.cta_type}.")
    return llm.structured(system=skill("copywriter"), prompt="\n\n".join(parts),
                          schema=Challenger, effort=settings.effort["copywriter"])


def write_linkedin(llm: LLM, settings: Settings, brain: BusinessBrain, campaign_icp: CampaignICP,
                   brief: CampaignBrief, seq: Sequence | None, previous: LinkedInCopy | None = None,
                   issues: list[CritiqueIssue] | None = None, keys: list[str] | None = None,
                   signals: bool = False, company=None) -> LinkedInCopy:
    """The LinkedIn invitation note and messages, in the same voice and on the same proof as the emails.
    `seq` is None for a LinkedIn-only campaign; `keys` are the copy keys its outreach steps use."""
    parts = [
        block("business_brain", brain),
        *company_block(company),
        block("campaign_icp", campaign_icp),
        block("campaign_brief", brief),
        block("email_sequence", seq if seq is not None else
              "None: this campaign runs on LinkedIn only. Use only the standard placeholders "
              "(first_name, last_name, company_name, title, sender_first_name, sender_company"
              + (", signal_line" if signals else "") + ")."),
    ]
    if signals:
        parts.append(SIGNAL_RULE.format(where="the invitation note (when there is one) and message_1"))
    if keys:
        extra = [k for k in keys if k.startswith("message_") and k[8:].isdigit() and int(k[8:]) > 2]
        parts.append(block("texts_the_outreach_steps_use", keys))
        if "invite_note" not in keys:
            parts.append("The outreach steps send the invitation without a note: set invite_note to ''.")
        if extra:
            parts.append(f"Also write {', '.join(extra)} in extra_messages, in that order: each a short, new "
                         "follow-up (20-60 words) that builds on the one before.")
    if previous and issues:
        parts += [block("previous_draft", previous),
                  block("problems", [i.model_dump() for i in issues]),
                  "Revise the previous draft and fix every problem with severity 'block'."]
    else:
        parts.append(f"Write the LinkedIn steps for campaign '{brief.name}', sent from the LinkedIn account of a "
                     f"person at {brain.company_name}.")
    return llm.structured(system=skill("linkedin_copywriter"), prompt="\n\n".join(parts),
                          schema=LinkedInCopy, effort=settings.effort["copywriter"])
