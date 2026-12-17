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

from pydantic import BaseModel, Field, ValidationError, field_validator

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


IMAGE_URL_MAX = 1000


def image_url(value) -> str:
    """A picture link the app may show: an http(s) URL of at most IMAGE_URL_MAX characters, else ''."""
    url = str(value or "").strip() if isinstance(value, str) else ""
    if len(url) > IMAGE_URL_MAX or any(c.isspace() for c in url):
        return ""
    return url if url.lower().startswith(("https://", "http://")) and len(url) > len("https://") else ""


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
    photo_url: str = Field(default="", description="The person's profile photo (http(s) URL), for the app.")
    company_logo_url: str = Field(default="", description="The company's logo (http(s) URL), for the app.")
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

    @field_validator("photo_url", "company_logo_url", mode="before")
    @classmethod
    def _image(cls, value) -> str:
        return image_url(value)

    def fill_images(self, photo_url: str = "", company_logo_url: str = "") -> list[str]:
        """Take a profile photo or company logo a source gave: only into an empty field, and only a valid
        http(s) link (a known picture is never replaced by nothing). A LinkedIn-hosted picture expires, so a
        fresh LinkedIn link replaces an older one. Returns the fields changed."""
        changed = []
        for field, value in (("photo_url", photo_url), ("company_logo_url", company_logo_url)):
            url = image_url(value)
            old = getattr(self, field)
            if url and (not old or (url != old and "licdn.com" in old and "licdn.com" in url)):
                setattr(self, field, url)
                changed.append(field)
        if changed:
            self.updated_at = now()
        return changed

    def reject(self, reason: str) -> None:
        self.status, self.reject_reason, self.updated_at = "rejected", reason, now()

    def move(self, status: Status) -> None:
        self.status, self.updated_at = status, now()

    @property
    def surname(self) -> str:
        """The last name to put in a message or a sending platform: '' when Apollo masked it ("We***s")."""
        return real_name(self.last_name)

    def fill_identity(self, person: dict) -> list[str]:
        """Take a data provider's answer about who this lead is (first_name, last_name, linkedin_url, title,
        photo_url, company_logo_url): it fills what the lead does not know yet and replaces a masked surname.
        Returns the fields changed."""
        changed = self.fill_images((person or {}).get("photo_url"), (person or {}).get("company_logo_url"))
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


def remember_images(campaign_dir: Path, lead: Lead, photo_url: str = "", company_logo_url: str = "") -> bool:
    """A photo or logo read along the way (a LinkedIn profile visit): put it on the lead in memory and in the
    campaign's leads.jsonl, when the lead has none yet. Never raises: a picture must not stop outreach."""
    try:
        if not lead.fill_images(photo_url, company_logo_url):
            return False
        store = LeadStore(Path(campaign_dir))
        leads = store.load()
        hit = next((x for x in leads if x.key == lead.key), None)
        if hit is not None and hit.fill_images(lead.photo_url, lead.company_logo_url):
            store.save(leads)
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not store a lead's photo: %s", str(exc)[:200])
        return False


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
