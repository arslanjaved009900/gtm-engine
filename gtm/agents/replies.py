"""Reply Handler: classifies replies and drafts the sender persona's answer."""

from __future__ import annotations

from gtm.agents.base import block, skill
from gtm.config import Settings
from gtm.llm import LLM
from gtm.schemas import BusinessBrain, FollowUpDraft, ReplyDecisions


def handle_replies(llm: LLM, settings: Settings, brain: BusinessBrain, replies: list[dict]) -> ReplyDecisions:
    prompt = "\n\n".join([
        block("business_brain", brain),
        block("replies", replies),
        "Classify every reply and write the answer where one is needed. "
        "Return one decision per reply, using its reply_id.",
    ])
    return llm.structured(system=skill("reply_handler"), prompt=prompt,
                          schema=ReplyDecisions, effort=settings.effort["replies"])


def write_follow_up(llm: LLM, settings: Settings, brain: BusinessBrain, follow_up: dict,
                    calendar: dict) -> FollowUpDraft:
    prompt = "\n\n".join([
        block("business_brain", brain),
        block("follow_up", follow_up),
        block("calendar", calendar),
        "Write the follow-up, or return an empty answer when one would be unwelcome.",
    ])
    return llm.structured(system=skill("follow_up"), prompt=prompt, schema=FollowUpDraft,
                          effort=settings.effort["replies"])
