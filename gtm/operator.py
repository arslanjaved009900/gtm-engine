"""Campaign Operator: turns an approved sequence and a qualified list into an Instantly campaign.

It creates the campaign paused, uploads leads, and activates only when asked and only
after the Guardian's preflight passes. It is idempotent: re-running uploads only leads
not yet uploaded and never creates a second campaign.
"""

from __future__ import annotations

import html
import json
import re
from pathlib import Path

from gtm.leads import Lead, now
from gtm.schemas import BusinessBrain, CampaignBrief, Sequence

# Our placeholders -> Instantly's built-in lead fields. Custom variables keep their names.
BUILTIN_VARS = {"first_name": "firstName", "last_name": "lastName", "company_name": "companyName"}
VAR_RE = re.compile(r"{{\s*([a-zA-Z0-9_]+)\s*}}")


class LaunchError(RuntimeError):
    pass


def to_instantly_text(text: str) -> str:
    return VAR_RE.sub(lambda m: "{{" + BUILTIN_VARS.get(m.group(1), m.group(1)) + "}}", text)


def to_html(body: str) -> str:
    """Plain text -> the simple HTML Instantly expects: one <div> per line, blank lines kept."""
    lines = to_instantly_text(body).strip().split("\n")
    return "".join(f"<div>{html.escape(line, quote=False) or '<br>'}</div>" for line in lines)


def build_sequences(seq: Sequence) -> list[dict]:
    lengths = {len(v.steps) for v in seq.variants}
    if len(lengths) != 1:
        raise LaunchError("All variants must have the same number of steps to run as A/B in one campaign.")
    steps = []
    for i in range(lengths.pop()):
        variant_steps = [v.steps[i] for v in seq.variants]
        steps.append({
            "type": "email",
            "delay": variant_steps[0].day_offset if i else 0,
            "variants": [{"subject": to_instantly_text(s.subject), "body": to_html(s.body)}
                         for s in variant_steps],
        })
    return [{"steps": steps}]


def build_campaign(*, name: str, seq: Sequence, brief: CampaignBrief, senders: list[str],
                   daily_limit: int) -> dict:
    start, end = brief.sending_window.split("-")
    return {
        "name": name,
        "campaign_schedule": {"schedules": [{
            "name": "Business hours",
            "timing": {"from": start.strip(), "to": end.strip()},
            "days": {str(d): True for d in brief.sending_days},
            "timezone": brief.sending_timezone,
        }]},
        "sequences": build_sequences(seq),
        "email_list": senders,
        "daily_limit": daily_limit,
        "stop_on_reply": True,
        "stop_on_auto_reply": False,
        "open_tracking": False,      # tracking pixels and rewritten links hurt cold deliverability
        "link_tracking": False,
        "text_only": True,
    }


def lead_payload(lead: Lead, sender_first_name: str) -> dict:
    return {
        "email": lead.email,
        "first_name": lead.first_name,
        "last_name": lead.last_name,
        "company_name": lead.company_name,
        "website": lead.company_domain,
        "custom_variables": {**lead.variables, "title": lead.title, "sender_first_name": sender_first_name},
    }


def required_variables(seq: Sequence) -> set[str]:
    used = {m for v in seq.variants for s in v.steps for m in VAR_RE.findall(f"{s.subject}\n{s.body}")}
    return used - set(BUILTIN_VARS) - {"title", "sender_first_name"}


def ready_leads(leads: list[Lead], seq: Sequence) -> tuple[list[Lead], list[str]]:
    needed = required_variables(seq)
    ready, problems = [], []
    for lead in leads:
        if lead.status != "researched":
            continue
        missing = [v for v in needed if not lead.variables.get(v)]
        if missing:
            problems.append(f"{lead.key}: missing {', '.join(missing)}")
        else:
            ready.append(lead)
    return ready, problems


class LaunchRecord:
    def __init__(self, campaign_dir: Path):
        self.path = campaign_dir / "launch.json"

    def load(self) -> dict:
        return json.loads(self.path.read_text()) if self.path.exists() else {}

    def save(self, data: dict) -> None:
        self.path.write_text(json.dumps({**data, "updated_at": now()}, indent=2))


def sender_first_name(brain: BusinessBrain) -> str:
    return brain.sender_persona.name.split()[0] if brain.sender_persona.name else ""
