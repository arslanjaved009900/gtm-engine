"""Autopilot Reviewer: approves a document in place of the account lead, or says why not."""

from __future__ import annotations

from pydantic import BaseModel

from gtm.agents.base import block, skill
from gtm.config import Settings
from gtm.llm import LLM
from gtm.schemas import Review


def review(llm: LLM, settings: Settings, *, kind: str, document: BaseModel,
           context: dict[str, BaseModel | dict | str]) -> Review:
    prompt = "\n\n".join([
        *(block(tag, value) for tag, value in context.items()),
        block(f"{kind}_to_review", document),
        f"Review this {kind.replace('_', ' ')}. Would an experienced outbound lead approve it as is?",
    ])
    return llm.structured(system=skill("autopilot_reviewer"), prompt=prompt,
                          schema=Review, effort=settings.effort["reviewer"])
