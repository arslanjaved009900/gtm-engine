"""Copywriter: writes the sequence, and revises it against a critique."""

from __future__ import annotations

import re

from pydantic import BaseModel, Field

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


class PersonalMessage(BaseModel):
    """One LinkedIn message for one lead. Plain text the account can send as-is."""
    text: str = Field(description="The message for this one person. Plain sentences, no markdown, no links, "
                                  "no sign-off. A connection note is under 200 characters and makes no pitch. "
                                  "A first message is 40 to 90 words. A follow-up is under 60 words. One easy ask.")


def write_personal_linkedin(llm: LLM, settings: Settings, *, brain: BusinessBrain, icp: dict, brief: dict,
                            lead: dict, step_brief: str, follow_up: bool, earlier: str) -> str:
    """A LinkedIn message for one person, from the offer, the ICP and that person's facts."""
    parts = [
        block("company", {"name": brain.company_name, "one_liner": brain.one_liner,
                          "offer": brain.offer.model_dump(), "tone": brain.tone_of_voice,
                          "forbidden_claims": brain.forbidden_claims,
                          "sender": brain.sender_persona.model_dump()}),
        block("who_this_campaign_is_for", icp or "The client chose the audience in the app; no extra target notes."),
        block("campaign", brief or {}),
        block("this_person", lead),
        block("what_this_step_should_do", step_brief or "A short first message and one easy ask."),
        "Follow-up: a new point, shorter than the message already sent." if follow_up
        else "This is the first LinkedIn message to them.",
    ]
    if earlier:
        parts.append(block("message_already_sent", earlier))
    parts.append("This is one message for one person. Follow that section of your instructions. "
                 "Write it now, from the facts above only. Do not invent numbers, quotes, funding or a meeting.")
    text = llm.structured(system=skill("linkedin_copywriter"), prompt="\n\n".join(parts),
                          schema=PersonalMessage, effort=settings.effort["copywriter"]).text
    return _plain(text)


class PersonalEmail(BaseModel):
    """One email for one lead. Subject and body the mailbox can send as-is."""
    subject: str = Field(description="2 to 4 words, lowercase or sentence case. No Re:, no quotes, no links. "
                                     "Empty when this is a follow-up that should stay in the same thread.")
    body: str = Field(description="The email for this one person. Plain sentences, blank lines between short "
                                  "paragraphs, no markdown, no links, no sign-off. A first email stays under 100 "
                                  "words. A follow-up stays under 50 and adds a new point. One easy ask.")


def write_personal_email(llm: LLM, settings: Settings, *, brain: BusinessBrain, icp: dict, brief: dict,
                         lead: dict, step_brief: str, follow_up: bool, earlier: str) -> tuple[str, str]:
    """An email for one person, from the offer, the ICP and that person's facts."""
    parts = [
        block("company", {"name": brain.company_name, "one_liner": brain.one_liner,
                          "offer": brain.offer.model_dump(), "tone": brain.tone_of_voice,
                          "forbidden_claims": brain.forbidden_claims,
                          "sender": brain.sender_persona.model_dump()}),
        block("who_this_campaign_is_for", icp or "The client chose the audience in the app; no extra target notes."),
        block("campaign", brief or {}),
        block("this_person", lead),
        block("what_this_step_should_do", step_brief or "A short email and one easy ask."),
        "Follow-up in the same thread: under 50 words, a new point, empty subject." if follow_up
        else "This is the first email to them.",
    ]
    if earlier:
        parts.append(block("email_already_sent", earlier))
    parts.append("This is one email for one person. Follow that section of your instructions. "
                 "Write it now, from the facts above only. Do not invent numbers, quotes, funding or a meeting.")
    written = llm.structured(system=skill("copywriter"), prompt="\n\n".join(parts),
                             schema=PersonalEmail, effort=settings.effort["copywriter"])
    return _subject(written.subject), _email_body(written.body)


def _subject(text: str) -> str:
    one = _plain(text).split("\n")[0]
    one = re.sub(r"^(re|fw|fwd)\s*:\s*", "", one, flags=re.I).strip()
    return one[:120]


def _email_body(text: str) -> str:
    """Drop links and markdown, keep the line breaks, and cap the length."""
    cleaned = re.sub(r"https?://\S+|www\.\S+", "", text or "")
    cleaned = re.sub(r"[*_`#]+", "", cleaned)
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    if len(cleaned) <= 4000:
        return cleaned
    cut = cleaned[:4000]
    return (cut.rsplit(" ", 1)[0] if " " in cut else cut).strip()


def _plain(text: str) -> str:
    """Drop links and markdown, and keep a LinkedIn message inside the length cap."""
    cleaned = re.sub(r"https?://\S+|www\.\S+", "", text or "")
    cleaned = re.sub(r"[*_`#]+", "", cleaned)
    cleaned = re.sub(r"[ \t]+", " ", cleaned).strip()
    if len(cleaned) <= 600:
        return cleaned
    cut = cleaned[:600]
    return (cut.rsplit(" ", 1)[0] if " " in cut else cut).strip()
