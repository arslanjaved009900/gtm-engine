"""Helpers shared by the agents: loading skill instructions and formatting inputs."""

from __future__ import annotations

from functools import cache
from pathlib import Path

import yaml
from pydantic import BaseModel

SKILLS_DIR = Path(__file__).resolve().parent.parent / "skills"


@cache
def skill(name: str) -> str:
    return (SKILLS_DIR / f"{name}.md").read_text()


def block(tag: str, content: str | BaseModel | dict | list) -> str:
    """Wrap one input in an XML-style tag so the model can tell the inputs apart."""
    if isinstance(content, BaseModel):
        text = content.model_dump_json(indent=2)
    elif isinstance(content, (dict, list)):
        text = yaml.safe_dump(content, sort_keys=False, allow_unicode=True)
    else:
        text = content
    return f"<{tag}>\n{text.strip()}\n</{tag}>"


COMPANY_NOTE = ("company_knowledge is the client's own description of its products (value proposition, the pains "
                "they remove, key features) and of what customers got from them. Use it, next to the business "
                "brain, to say what is offered in the client's words and to pick the pain that fits; cite a customer "
                "result only as written there, and never add numbers or names it does not give.")


def company_block(company) -> list[str]:
    """The client's Company knowledge (gtm/knowledge.py company_knowledge) as prompt parts: [] when absent."""
    if not company:
        return []
    return [block("company_knowledge", company), COMPANY_NOTE]
