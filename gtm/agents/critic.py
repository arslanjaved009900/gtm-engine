"""Copy Critic: model review merged with the deterministic checks, plus the pass rule."""

from __future__ import annotations

from dataclasses import dataclass, field

from gtm.agents.base import block, skill
from gtm.checks import check_sequence
from gtm.config import Settings
from gtm.llm import LLM
from gtm.schemas import (BusinessBrain, CampaignBrief, CampaignICP, Critique, EmailCritique,
                         Sequence)

SCORE_FIELDS = ("relevance", "specificity", "clarity", "cta", "tone")


@dataclass
class Verdict:
    passed: bool
    reasons: list[str] = field(default_factory=list)


def average(email: EmailCritique) -> float:
    return sum(getattr(email, f) for f in SCORE_FIELDS) / len(SCORE_FIELDS)


def critique_sequence(llm: LLM, settings: Settings, seq: Sequence, brain: BusinessBrain,
                      campaign_icp: CampaignICP, brief: CampaignBrief) -> Critique:
    prompt = "\n\n".join([
        block("business_brain", brain),
        block("campaign_icp", campaign_icp),
        block("campaign_brief", brief),
        block("sequence", seq),
        "Review every email in every variant. Return one entry per email.",
    ])
    review = llm.structured(system=skill("copy_critic"), prompt=prompt,
                            schema=Critique, effort=settings.effort["critic"])
    return merge_checks(review, seq, brain, brief)


def merge_checks(review: Critique, seq: Sequence, brain: BusinessBrain,
                 brief: CampaignBrief) -> Critique:
    """Add the code-enforced issues to the model's review. Emails the model skipped get score 0."""
    by_key = {(e.variant_id, e.step): e for e in review.emails}
    merged: list[EmailCritique] = []
    for key, issues in check_sequence(seq, brain=brain, brief=brief).items():
        email = by_key.get(key) or EmailCritique(
            variant_id=key[0], step=key[1], relevance=0, specificity=0, clarity=0, cta=0, tone=0,
            issues=[], unsupported_claims=["Not reviewed by the critic model."])
        existing = {(i.rule, i.detail) for i in email.issues}
        email.issues = email.issues + [i for i in issues if (i.rule, i.detail) not in existing]
        merged.append(email)
    return Critique(emails=merged, summary=review.summary)


def judge(critique: Critique, settings: Settings) -> Verdict:
    reasons: list[str] = []
    for email in critique.emails:
        label = f"{email.variant_id}{email.step}"
        blocks = [i for i in email.issues if i.severity == "block"]
        if blocks:
            reasons.append(f"{label}: {len(blocks)} blocking issue(s): " + "; ".join(i.rule for i in blocks))
        if email.unsupported_claims:
            reasons.append(f"{label}: unsupported claims: " + "; ".join(email.unsupported_claims))
        if average(email) < settings.min_average_score:
            reasons.append(f"{label}: average score {average(email):.1f} < {settings.min_average_score}")
    return Verdict(passed=not reasons, reasons=reasons)
