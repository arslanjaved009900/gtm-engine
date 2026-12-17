"""Lead records for one campaign, stored as JSON lines next to the campaign's documents.

Unlike strategy documents, a lead list is a working set that changes as leads move
through the pipeline, so it is rewritten in place rather than versioned. Every
change is also recorded in the event log.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

log = logging.getLogger(__name__)


def jsonl_lines(text: str) -> list[str]:
    """The records of a .jsonl file. Split on newlines only: str.splitlines() also splits on
    characters such as U+2028 (line separator), which JSON keeps unescaped inside strings, so a
    website or reply quoting one would cut a record in two."""
    return [line for line in text.split("\n") if line.strip()]

Status = Literal["found", "no_email", "enriched", "verified", "rejected", "qualified", "researched", "uploaded"]
Verification = Literal["", "verified", "catch_all", "invalid", "risky", "pending", "unknown"]


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Lead(BaseModel):
    key: str = Field(description="Stable id: '<source>:<source_id>'.")
    source: str
    source_id: str
    first_name: str = ""
    last_name: str = ""
    title: str = ""
    seniority: str = ""
    linkedin_url: str = ""
    location: str = ""
    company_name: str = ""
    company_domain: str = ""
    company_info: dict[str, str] = Field(default_factory=dict)
    email: str = ""
    email_source: str = ""
    verification: Verification = ""
    credits_spent: int = 0
    fit_score: int | None = None
    fit_reasons: list[str] = Field(default_factory=list)
    variables: dict[str, str] = Field(default_factory=dict, description="Custom {{variables}} for this lead.")
    variable_sources: dict[str, str] = Field(default_factory=dict, description="Variable -> source URL.")
    fallback_variables: list[str] = Field(default_factory=list)
    status: Status = "found"
    reject_reason: str = ""
    signal: dict[str, str] | None = Field(
        default=None, description="The LinkedIn signal that found this lead (gtm/signals.py): group, text, url, at, "
                                  "and the plain facts the first message may use (action, topic, by).")
    updated_at: str = Field(default_factory=now)

    def reject(self, reason: str) -> None:
        self.status, self.reject_reason, self.updated_at = "rejected", reason, now()

    def move(self, status: Status) -> None:
        self.status, self.updated_at = status, now()

    @property
    def surname(self) -> str:
        """The last name to put in a message or a sending platform: '' when Apollo masked it ("We***s")."""
        return real_name(self.last_name)

    def fill_identity(self, person: dict) -> list[str]:
        """Take a data provider's answer about who this lead is (first_name, last_name, linkedin_url, title):
        it fills what the lead does not know yet and replaces a masked surname. Returns the fields changed."""
        changed = []
        for field in ("first_name", "last_name", "linkedin_url", "title"):
            value = str((person or {}).get(field) or "").strip()
            if not value or masked(value):
                continue
            have = getattr(self, field)
            if not have or (field == "last_name" and masked(have)):
                setattr(self, field, value)
                changed.append(field)
        if changed:
            self.updated_at = now()
        return changed


def masked(name: str) -> bool:
    """Apollo hides part of some last names on some plans ("We***s"): such a name is unknown, not real."""
    return "*" in str(name or "")


def real_name(name: str) -> str:
    """The name as it may be used or sent: '' for a masked one."""
    return "" if masked(name) else str(name or "").strip()


def contact_key(lead: Lead) -> str:
    """The key a lead's outreach steps are filed under: its email, or for a lead found on LinkedIn with no
    email (a LinkedIn-only agent needs none) 'li:<public id>'. '' when it has neither."""
    if lead.email:
        return lead.email.strip().lower()
    from gtm.providers.unipile import public_identifier
    pid = public_identifier(lead.linkedin_url)
    return f"li:{pid.lower()}" if pid else ""


class LeadStore:
    def __init__(self, campaign_dir: Path):
        self.dir = campaign_dir
        self.path = campaign_dir / "leads.jsonl"
        self.state_path = campaign_dir / "list_state.json"

    def load(self) -> list[Lead]:
        if not self.path.exists():
            return []
        leads = []
        for line in jsonl_lines(self.path.read_text()):
            try:
                leads.append(Lead.model_validate_json(line))
            except ValidationError as exc:              # one damaged record must not stop the campaign
                log.warning("Skipping an unreadable lead in %s: %s", self.path, str(exc)[:200])
        return leads

    def save(self, leads: list[Lead]) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text("".join(lead.model_dump_json() + "\n" for lead in leads))
        os.replace(tmp, self.path)  # atomic: a crash never leaves a half-written list

    def state(self) -> dict:
        return json.loads(self.state_path.read_text()) if self.state_path.exists() else {}

    def save_state(self, state: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(json.dumps(state, indent=2))

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for lead in self.load():
            out[lead.status] = out.get(lead.status, 0) + 1
        return out
