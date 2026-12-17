"""Follow-ups the conversation asked for, and referrals turned into leads.

- "Not now, try me in March" -> a check-in on the date the Reply Handler set (follow_up_days).
- An out-of-office reply with a return date -> a check-in the day after they are back, and (with our own
  sender) the lead's next sequence email waits until then too.
- A no-show -> a short "sorry we missed you, another time?" the same day.
- "Talk to Sarah <sarah@acme.com>" -> Sarah becomes a lead in the same campaign, with the referrer's
  company, and goes through verification, scoring and research like anyone else. A referral with no
  email becomes a task for a person.

Queue: `followups.json` in the client folder. Each item is done once (sent, drafted or skipped).
"""

from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

from gtm.leads import Lead, now

log = logging.getLogger(__name__)
UTC = timezone.utc
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
MAX_FOLLOW_UP_DAYS = 365


class FollowUps:
    def __init__(self, client_dir: Path, clock=lambda: datetime.now(UTC)):
        self.path = client_dir / "followups.json"
        self.clock = clock
        self.items: list[dict] = json.loads(self.path.read_text()) if self.path.exists() else []

    def save(self) -> None:
        self.path.write_text(json.dumps(self.items, indent=2))

    def schedule(self, *, email: str, campaign: str, days: int, kind: str, reason: str,
                 reply: dict | None = None, due_at: datetime | None = None) -> dict | None:
        """Queue a follow-up `days` from now (or at `due_at`). One open item per lead and kind: a newer
        one replaces it."""
        days = max(0, min(int(days), MAX_FOLLOW_UP_DAYS))
        latest = self.clock() + timedelta(days=MAX_FOLLOW_UP_DAYS)
        due = min(max(due_at, self.clock()), latest) if due_at else self.clock() + timedelta(days=days)
        email = email.lower()
        self.items = [i for i in self.items if not (i["email"] == email and i["kind"] == kind
                                                   and i["status"] == "open")]
        item = {"email": email, "campaign": campaign, "kind": kind, "reason": reason[:300],
                "due": due.isoformat(timespec="seconds"),
                "status": "open", "created_at": now(),
                "reply_id": (reply or {}).get("id", ""), "eaccount": (reply or {}).get("eaccount", ""),
                "subject": (reply or {}).get("subject", ""), "thread_id": (reply or {}).get("thread_id", "")}
        self.items.append(item)
        self.save()
        return item

    def cancel(self, email: str, why: str) -> None:
        """A lead who writes again, books or opts out needs no scheduled check-in."""
        changed = False
        for i in self.items:
            if i["email"] == email.lower() and i["status"] == "open":
                i.update(status="cancelled", closed_at=now(), note=why)
                changed = True
        if changed:
            self.save()

    def due(self) -> list[dict]:
        t = self.clock()
        return [i for i in self.items if i["status"] == "open" and datetime.fromisoformat(i["due"]) <= t]

    def close(self, item: dict, status: str, note: str = "") -> None:
        item.update(status=status, closed_at=now(), note=note)
        self.save()


def parse_referral(text: str) -> tuple[str, str, str]:
    """(email, first_name, last_name) from 'Sarah Lee <sarah@acme.com>', 'sarah@acme.com' or 'Sarah Lee'."""
    text = (text or "").strip()
    m = EMAIL_RE.search(text)
    email = m.group(0).lower().strip(".") if m else ""
    name = EMAIL_RE.sub("", text).replace("<", " ").replace(">", " ").replace("(", " ").replace(")", " ")
    parts = [p for p in re.split(r"[\s,]+", name) if p and p.isalpha()]
    first = parts[0].capitalize() if parts else ""
    last = " ".join(parts[1:]).title() if len(parts) > 1 else ""
    if not first and email:
        local = email.split("@")[0]
        bits = re.split(r"[._-]", local)
        if len(bits) >= 2 and all(b.isalpha() for b in bits[:2]):
            first, last = bits[0].capitalize(), bits[1].capitalize()
    return email, first, last


def referral_lead(referred: str, referrer: Lead | None, referrer_email: str) -> Lead | None:
    """A lead for the referred person, or None when there is no email (a person follows up instead)."""
    email, first, last = parse_referral(referred)
    if not email or email == referrer_email.lower():
        return None
    domain = email.split("@")[1]
    return Lead(key=f"referral:{email}", source="referral", source_id=email, first_name=first, last_name=last,
                company_name=referrer.company_name if referrer else "",
                company_domain=referrer.company_domain if referrer else domain,
                company_info=dict(referrer.company_info) if referrer else {},
                location=referrer.location if referrer else "",
                email=email, email_source=f"referral from {referrer_email}", status="enriched")


# --------------------------------------------------------------------------- out of office
OOO_CHECK_IN_HOUR = 14          # UTC: morning in the Americas, afternoon in Europe
OOO_PAUSE_EXTRA_DAYS = 2        # the next sequence email waits a little longer than the check-in


def return_date_of(d, r: dict, today: date) -> date | None:
    """The day an out-of-office lead is back: the Reply Handler's date, else the one our own sender read
    from the auto-reply, else today plus the follow-up days the Reply Handler set."""
    for value in (getattr(d, "return_date", ""), r.get("return_date", "")):
        try:
            back = date.fromisoformat(str(value)[:10]) if value else None
        except ValueError:
            back = None
        if back and today <= back <= today + timedelta(days=MAX_FOLLOW_UP_DAYS):
            return back
    days = int(getattr(d, "follow_up_days", 0) or 0)
    return today + timedelta(days=days) if days > 0 else None


def out_of_office(ap, name: str, rec: dict, r: dict, d, lead: str) -> dict | None:
    """Queue a check-in for the day after the lead is back (the not-now mechanism), and hold their next
    sequence email until after it when the sender can (our own sender can; Instantly keeps its schedule)."""
    if not ap.cfg.follow_ups or not lead:
        return None
    t = ap.wallclock()
    back = return_date_of(d, r, t.date())
    if back is None:
        return None
    due = datetime.combine(back + timedelta(days=1), time(OOO_CHECK_IN_HOUR), tzinfo=UTC)
    item = FollowUps(ap.store.dir, clock=ap.wallclock).schedule(
        email=lead, campaign=name, days=0, kind="out_of_office", due_at=due,
        reason=f"out of office until {back.isoformat()}: {getattr(d, 'summary', '')}"[:300], reply=r)
    sender = ap._sender()
    if sender is not None and hasattr(sender, "pause_lead") and rec.get("campaign_id"):
        try:
            sender.pause_lead(rec["campaign_id"], lead, due + timedelta(days=OOO_PAUSE_EXTRA_DAYS))
        except Exception as exc:  # noqa: BLE001 - the check-in is still queued
            log.warning("Could not hold the next email to %s: %s", lead, exc)
    ap.deals.set_next(lead, "check in after their time away", due)
    ap.report.actions.append(f"{name}: {lead} is away until {back.isoformat()}; check-in queued for the day after")
    return item
