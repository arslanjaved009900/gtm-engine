"""Reply Handler: classifies replies and drafts the sender persona's answer."""

from __future__ import annotations

from gtm.agents.base import block, skill
from gtm.config import Settings
from gtm.llm import LLM
from gtm.schemas import BusinessBrain, ReplyDecisions


def handle_replies(llm: LLM, settings: Settings, brain: BusinessBrain, replies: list[dict]) -> ReplyDecisions:
    prompt = "\n\n".join([
        block("business_brain", brain),
        block("replies", replies),
        "Classify every reply and write the answer where one is needed. "
        "Return one decision per reply, using its reply_id.",
    ])
    return llm.structured(system=skill("reply_handler"), prompt=prompt,
                          schema=ReplyDecisions, effort=settings.effort["replies"])
