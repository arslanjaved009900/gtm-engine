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
from gtm.sending import EMAIL_GAP_MIN, Schedule

# Our placeholders -> Instantly's built-in lead fields. Custom variables keep their names.
# sender_first_name becomes Instantly's own variable for the inbox that actually sends the email,
# so the sign-off is right whichever of the campaign's inboxes Instantly picks.
BUILTIN_VARS = {"first_name": "firstName", "last_name": "lastName", "company_name": "companyName",
                "sender_first_name": "sendingAccountFirstName"}
VAR_RE = re.compile(r"{{\s*([a-zA-Z0-9_]+)\s*}}")


class LaunchError(RuntimeError):
    pass


def to_instantly_text(text: str) -> str:
    return VAR_RE.sub(lambda m: "{{" + BUILTIN_VARS.get(m.group(1), m.group(1)) + "}}", text)


def to_html(body: str) -> str:
    """Plain text -> the simple HTML Instantly expects: one <div> per line, blank lines kept."""
    lines = to_instantly_text(body).strip().split("\n")
    return "".join(f"<div>{html.escape(line, quote=False) or '<br>'}</div>" for line in lines)


def personal_subject_var(step: int) -> str:
    return f"personal_subject_{step}"


def personal_body_var(step: int) -> str:
    return f"personal_body_{step}"


def with_personal_placeholders(seq: Sequence, steps: set[int]) -> Sequence:
    """A copy of the sequence whose personalized steps are filled per lead at send time."""
    if not steps:
        return seq
    variants = []
    for variant in seq.variants:
        replaced = []
        for email_step in variant.steps:
            if email_step.step in steps:
                replaced.append(email_step.model_copy(update={
                    "subject": "{{" + personal_subject_var(email_step.step) + "}}",
                    "body": "{{" + personal_body_var(email_step.step) + "}}",
                    "claims": [],
                }))
            else:
                replaced.append(email_step)
        variants.append(variant.model_copy(update={"steps": replaced}))
    return seq.model_copy(update={"variants": variants})


def personal_shell(name: str, steps: list[int]) -> Sequence:
    """A sequence of plain steps, one per personal email, for a campaign that has no shared copy."""
    from gtm.schemas import EmailStep, Variant
    top = max(steps) if steps else 1
    email_steps = [EmailStep(step=i, day_offset=0 if i == 1 else 3, purpose="Personal email",
                             subject="Hello", body="Hello", claims=[]) for i in range(1, top + 1)]
    return Sequence(campaign_name=name,
                    variants=[Variant(variant_id="A", angle="personal", steps=email_steps, retired=False, tests="")],
                    personalization_variables=[], notes_for_reviewer="")


def build_sequences(seq: Sequence) -> list[dict]:
    lengths = {len(v.steps) for v in seq.variants}
    if len(lengths) != 1:
        raise LaunchError("All variants must have the same number of steps to run as A/B in one campaign.")
    steps = []
    n = lengths.pop()
    for i in range(n):
        variant_steps = [v.steps[i] for v in seq.variants]
        steps.append({
            "type": "email",
            # Instantly's `delay` is the wait AFTER this step before the next one; our day_offset is
            # the wait BEFORE a step. Step i therefore carries step i+1's offset; the last carries 0.
            # (Putting it on the step itself sent email 2 right after email 1.)
            "delay": seq.variants[0].steps[i + 1].day_offset if i + 1 < n else 0,
            # A version a test dropped stays in place, switched off: Instantly tracks each person's
            # version by position, so removing one would move people onto another version mid-sequence.
            "variants": [{"subject": to_instantly_text(s.subject), "body": to_html(s.body),
                          **({"v_disabled": True} if v.retired else {})}
                         for s, v in zip(variant_steps, seq.variants)],
        })
    return [{"steps": steps}]


def campaign_daily_limit(per_inbox: int, senders: list[str]) -> int:
    """Instantly's campaign daily_limit is the total for the campaign, not per inbox. Each inbox's own
    daily limit in Instantly still caps what that inbox sends."""
    return per_inbox * max(1, len(senders))


UK_EUROPE = {"united kingdom", "uk", "great britain", "england", "scotland", "wales", "northern ireland",
             "ireland", "germany", "france", "netherlands", "spain", "italy", "sweden", "denmark", "norway",
             "belgium", "switzerland", "austria", "portugal", "finland", "poland", "europe"}
UK_TZ = "Europe/Isle_of_Man"     # Instantly's list has no Europe/London; the Isle of Man keeps UK time
SETTINGS_VERSION = 2             # raise when sending_settings changes, to re-apply it to live campaigns


def schedule_for(brief: CampaignBrief) -> tuple[str, str, str]:
    """(timezone, from, to). A brief left on the default US window gets hours that suit its regions:
    UK/Europe only -> 09:00-17:00 UK time; US and UK together -> 09:00-12:00 US Eastern, which is
    14:00-17:00 in the UK. An explicitly chosen window is kept."""
    start, end = (x.strip() for x in brief.sending_window.split("-"))
    default = brief.sending_timezone == "America/Detroit" and (start, end) == ("09:00", "17:00")
    regions = {r.strip().lower() for r in brief.regions}
    europe = bool(regions & UK_EUROPE)
    other = bool(regions - UK_EUROPE)
    if default and europe and not other:
        return UK_TZ, "09:00", "17:00"
    if default and europe and other:
        return "America/Detroit", "09:00", "12:00"
    return brief.sending_timezone, start, end


# One-click List-Unsubscribe header. Sent in its own update after launch, never in the create call:
# if Instantly ever rejects the field, the launch still goes through.
UNSUBSCRIBE_HEADER = {"insert_unsubscribe_header": True}


def sending_settings(brief: CampaignBrief, schedule: Schedule | None = None) -> dict:
    """Schedule settings, for a new campaign and a live one. With `schedule` (planned from the leads'
    locations, see gtm/sending.py) its window is used; without, the brief's regions decide."""
    tz, start, end = (schedule.timezone, schedule.start, schedule.end) if schedule else schedule_for(brief)
    return {
        "campaign_schedule": {"schedules": [{
            "name": "Business hours",
            "timing": {"from": start, "to": end},
            "days": {str(d): True for d in brief.sending_days},
            "timezone": tz,
        }]},
    }


def build_campaign(*, name: str, seq: Sequence, brief: CampaignBrief, senders: list[str],
                   daily_limit: int, schedule: Schedule | None = None, daily_total: int | None = None) -> dict:
    """daily_limit is per inbox (what the Guardian decides); the payload carries the campaign total,
    planned from each inbox's real limit when `daily_total` is given (see gtm/sending.py)."""
    return {
        "name": name,
        **sending_settings(brief, schedule),
        "sequences": build_sequences(seq),
        "email_list": senders,
        "daily_limit": daily_total if daily_total is not None else campaign_daily_limit(daily_limit, senders),
        "email_gap": EMAIL_GAP_MIN,  # the random extra wait goes in its own update (see GAP_SETTINGS)
        "stop_on_reply": True,
        "stop_on_auto_reply": False,
        "open_tracking": False,      # tracking pixels and rewritten links hurt cold deliverability
        "link_tracking": False,
        "text_only": True,
    }


# Variables about the sender, not the lead: filled at upload, never asked of the Personalizer.
SENDER_VARS = {"sender_first_name", "sender_company"}


def lead_payload(lead: Lead, sender_first_name: str, sender_company: str = "") -> dict:
    from gtm.signals import signal_line
    return {
        "email": lead.email,
        "first_name": lead.first_name,
        "last_name": lead.surname,                 # never a masked one ("We***s")
        "company_name": lead.company_name,
        "website": lead.company_domain,
        "custom_variables": {**lead.variables, "title": lead.title, "sender_first_name": sender_first_name,
                             "signal_line": signal_line(lead),
                             **({"sender_company": sender_company} if sender_company else {})},
    }


def required_variables(seq: Sequence) -> set[str]:
    used = {m for v in seq.variants if not v.retired
            for s in v.steps for m in VAR_RE.findall(f"{s.subject}\n{s.body}")}
    return used - set(BUILTIN_VARS) - {"title", "signal_line"} - SENDER_VARS      # signal_line may be empty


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


PLACEHOLDERS = {"unknown", "tbd", "n/a", "na", "none", "-"}


def sender_first_name(brain: BusinessBrain) -> str:
    name = (brain.sender_persona.name or "").strip()
    return "" if not name or name.lower() in PLACEHOLDERS else name.split()[0]
