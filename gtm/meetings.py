"""Meeting care after the booking: reminders, changes the lead asks for, and changes made in the calendar.

Each autopilot run (about hourly):

- Calendar changes: every booked meeting in the next 14 days is read back from the calendar. Deleted or
  cancelled there: the meeting is cancelled (cancelled_by "calendar"). Moved there: its time is updated.
  The lead declined the invite: cancelled (cancelled_by "lead") and a follow-up offering new times is
  queued (sent or drafted like any follow-up). A calendar error never stops the run.
- Reminders: in the same thread the meeting was agreed in, a short reminder about a day before (20-28
  hours ahead) and a "see you soon" when it starts within 4 hours, each once (`reminders_sent`). Sent
  only when the Reply Handler may send; in draft mode the reminder waits as a draft in replies.jsonl.
- Reschedule or cancel by reply: the Reply Handler sets `meeting_action`; the event is moved (status
  "rescheduled", `rescheduled_from` kept) or cancelled (cancelled_by "lead", deal back to interested).

Everything here takes the running Autopilot (`ap`) for its sender, report, pipeline and settings.
"""

from __future__ import annotations

import json
import logging
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

from gtm.booking import MeetingBook, Slot, _ts
from gtm.followups import FollowUps
from gtm.leads import LeadStore, now

log = logging.getLogger(__name__)
UTC = timezone.utc

SYNC_DAYS = 14
REMINDERS = (("24h", 20, 28), ("soon", 0, 4))     # key, hours ahead from, to (the engine runs about hourly)
MIN_HOURS_BOOKED_FOR_24H = 12                     # a meeting booked this morning for tomorrow needs no reminder yet
LIVE = ("booked", "rescheduled")


def thread_from_reply(r: dict) -> dict:
    """Where a meeting was agreed: reminders and changes are answered in the same thread."""
    return {"reply_to_id": r.get("id", ""), "eaccount": r.get("eaccount", ""), "subject": r.get("subject", ""),
            "channel": r.get("channel") or "email"}


# --------------------------------------------------------------------------- reading
def campaign_meetings(client_dir: Path, since: datetime | None = None) -> dict[str, Counter]:
    """Per campaign: meetings booked, held, no-shows and cancelled (since a time, when given)."""
    path = Path(client_dir) / "meetings.json"
    meetings = json.loads(path.read_text()).get("meetings", []) if path.exists() else []
    out: dict[str, Counter] = {}
    for m in meetings:
        c = out.setdefault(m.get("campaign", ""), Counter())
        booked_at = _at(m.get("booked_at", ""))
        if since is None or (booked_at and booked_at >= since):
            c["booked"] += 1
        status = m.get("status", "").replace("-", "_")
        if status in ("held", "no_show", "cancelled"):
            done_at = _at(m.get("outcome_at", "") or m.get("cancelled_at", ""))
            if since is None or (done_at and done_at >= since):
                c[status] += 1
    return out


def _at(value: str) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def _lead_tz(ap, campaign: str, email: str) -> str:
    from gtm.sending import zone_for
    folder = ap.store.dir / "campaigns" / campaign
    if campaign and folder.exists():
        for lead in LeadStore(folder).load():
            if lead.email and lead.email.lower() == email and lead.location:
                tz = zone_for(lead.location)
                if tz:
                    return tz
    return ap.cfg.booking.host_timezone


def _first_names(ap, email: str) -> tuple[str, str]:
    """(lead's first name, sender's first name) for the reminder's greeting and sign-off."""
    lead = (ap.deals.deals.get(email, {}).get("name") or "").split(" ")[0]
    sender = ""
    try:
        from gtm.schemas import BusinessBrain
        sender = (ap.store.load("brain", BusinessBrain).sender_persona.name or "").split(" ")[0]
    except Exception:  # noqa: BLE001 - a missing profile only drops the sign-off
        pass
    return lead, sender


# --------------------------------------------------------------------------- sending in the thread
def deliver(ap, campaign: str, *, email: str, thread: dict, text: str, kind: str, summary: str,
            row_id: str) -> str:
    """Send `text` in the meeting's thread when the Reply Handler may send, else save it as a draft.
    Returns the row's status ("sent", "draft" or "send_failed"). Always recorded in replies.jsonl."""
    from gtm.approvals import channel_sender
    channel = thread.get("channel") or "email"
    row = {"reply_id": row_id, "at": now(), "from": email, "lead_email": email, "category": kind, "kind": kind,
           "summary": summary, "answer": text, "needs_human": False, "status": "draft",
           "subject": thread.get("subject", ""), "reply_to_id": thread.get("reply_to_id", ""),
           "eaccount": thread.get("eaccount", ""), "channel": channel}
    from gtm.agentspec import may_answer
    if may_answer(ap, campaign):
        try:
            if channel == "email":
                sender = ap._sender()
                if sender is not None and row["reply_to_id"] and row["eaccount"]:
                    sender.send_reply(reply_to_id=row["reply_to_id"], eaccount=row["eaccount"],
                                      subject=row["subject"], text=text)
                    row.update(status="sent", sent_at=now())
            else:
                fn = channel_sender(channel)
                if fn is not None:
                    fn(ap, campaign, row, text)
                    row.update(status="sent", sent_at=now())
        except Exception as exc:  # noqa: BLE001 - a failed send stays a draft for a person
            log.warning("Sending a %s to %s failed: %s", kind, email, exc)
            row.update(status="draft", send_error=str(exc)[:300])
    if row["status"] == "draft":
        ap.report.waiting.append(f"a person to send {kind.replace('_', ' ')} drafts in {campaign or 'meetings'}")
    path = ap.store.dir / "campaigns" / campaign / "replies.jsonl"
    if campaign and path.parent.exists():
        with path.open("a") as f:
            f.write(json.dumps(row) + "\n")
    return row["status"]


# --------------------------------------------------------------------------- reminders
def reminder_text(key: str, *, lead_first: str, sender_first: str, when: str, link: str) -> str:
    hello = f"Hi {lead_first}," if lead_first else "Hi,"
    join = f"Here is the link to join: {link}" if link.startswith("http") else "The calendar invite has the details."
    if key == "24h":
        body = f"A quick reminder of our call tomorrow, {when}. {join}"
        close = "Talk then,"
    else:
        body = f"See you soon: our call starts {when}. {join}"
        close = "See you shortly,"
    return "\n\n".join([hello, body, "\n".join(x for x in (close, sender_first) if x)])


def send_reminders(ap) -> int:
    """Reminders that came due: once each, never for cancelled or held meetings."""
    if ap.cfg.reply_mode == "off":
        return 0
    book = MeetingBook(ap.store.dir)
    t = ap.wallclock()
    done = 0
    for m in book.meetings:
        if m.get("status") not in LIVE or not m.get("thread"):
            continue
        start = _ts(m["start"])
        hours = (start - t).total_seconds() / 3600
        sent = m.setdefault("reminders_sent", [])
        for key, lo, hi in REMINDERS:
            if key in sent or not (lo <= hours <= hi):
                continue
            if key == "24h":
                booked_at = _at(m.get("rescheduled_at") or m.get("booked_at", ""))
                if booked_at and (t - booked_at) < timedelta(hours=MIN_HOURS_BOOKED_FOR_24H):
                    sent.append(key)          # agreed only hours ago: they remember
                    continue
            email = m["email"]
            tz = _lead_tz(ap, m.get("campaign", ""), email)
            lead_first, sender_first = _first_names(ap, email)
            when = Slot(start, _ts(m["end"])).label(tz)
            text = reminder_text(key, lead_first=lead_first, sender_first=sender_first, when=when,
                                 link=m.get("link", "") or "")
            status = deliver(ap, m.get("campaign", ""), email=email, thread=m["thread"], text=text, kind="reminder",
                             summary=f"{'day-before' if key == '24h' else 'starting soon'} reminder for {m['start']}",
                             row_id=f"reminder:{email}:{key}:{m['start']}")
            sent.append(key)
            done += 1
            if status == "sent":
                ap.report.actions.append(f"sent a meeting reminder to {email}")
            break                              # one reminder per meeting per run
    if done:
        book.save()
    return done


# --------------------------------------------------------------------------- calendar-side changes
def sync_calendar(ap, calendar) -> int:
    """Read each upcoming meeting back from the calendar and follow what happened there."""
    if calendar is None or not hasattr(calendar, "event"):
        return 0
    book = MeetingBook(ap.store.dir)
    t = ap.wallclock()
    changed = 0
    for m in book.upcoming(t, SYNC_DAYS):
        if not m.get("event_id"):
            continue
        try:
            ev = calendar.event(m["event_id"])
        except Exception as exc:  # noqa: BLE001 - a calendar outage must never stop the run
            log.warning("Could not read meeting %s from the calendar: %s", m["event_id"], exc)
            ap.report.errors.append(f"calendar: could not check the meeting with {m['email']} ({exc})"[:300])
            continue
        email = m["email"]
        if ev is None or ev.get("status") == "cancelled":
            _cancel(ap, m, by="calendar", why="deleted or cancelled in the calendar")
            changed += 1
        elif (ev.get("attendees") or {}).get(email) == "declined":
            _cancel(ap, m, by="lead", why="declined the calendar invite")
            if ap.cfg.follow_ups:
                thread = m.get("thread") or {}
                FollowUps(ap.store.dir, clock=ap.wallclock).schedule(
                    email=email, campaign=m.get("campaign", ""), days=0, kind="meeting_declined",
                    reason=f"declined the invite for {m['start']}; offer new times",
                    reply={"id": thread.get("reply_to_id", ""), "eaccount": thread.get("eaccount", ""),
                           "subject": thread.get("subject", "")})
            else:
                ap.report.waiting.append(f"a person to offer {email} new times (they declined the invite)")
            changed += 1
        else:
            start, end = ev.get("start"), ev.get("end")
            if start and end and start.year > 1970 and abs((start - _ts(m["start"])).total_seconds()) > 60:
                m.update(rescheduled_from=m["start"], start=start.astimezone(UTC).isoformat(),
                         end=end.astimezone(UTC).isoformat(), status="rescheduled", rescheduled_at=now(),
                         reminders_sent=[])
                ap.deals.set_next(email, "meeting", start)
                ap.report.actions.append(f"the meeting with {email} was moved in the calendar to {m['start']}")
                changed += 1
    if changed:
        book.save()
    return changed


def _cancel(ap, m: dict, *, by: str, why: str) -> None:
    m.update(status="cancelled", cancelled_by=by, cancelled_at=now(), cancel_reason=why)
    email = m["email"]
    ap.deals.move(email, "interested", f"meeting cancelled: {why}", force=True)
    ap.deals.set_next(email, "offer a new time" if by != "calendar" else "", ap.wallclock() if by != "calendar" else None)
    ap.report.actions.append(f"the meeting with {email} was cancelled ({why})")
    ap._emit("meeting.cancelled", m.get("campaign") or None, email=email, by=by)


def care(ap) -> None:
    """One run's meeting care: calendar changes first (a cancelled meeting gets no reminder), then reminders."""
    calendar = ap._calendar() if hasattr(ap, "_calendar") else None
    try:
        sync_calendar(ap, calendar)
    except Exception as exc:  # noqa: BLE001 - reminders still go out when the calendar check fails
        log.warning("Calendar check failed: %s", exc)
        ap.report.errors.append(f"calendar: {exc}"[:300])
    send_reminders(ap)


# --------------------------------------------------------------------------- changes asked for by reply
def change_from_reply(ap, name: str, cal: dict, r: dict, d, slots: dict[str, Slot]) -> str | None:
    """Move or cancel a booked meeting when the lead asks. None: not a change to a booked meeting (the
    usual booking and offering flow continues). Anything doubtful waits for a person."""
    email = (r.get("lead_email") or r["from"]).lower()
    book: MeetingBook = cal["book"]
    m = book.booked(email)
    action = getattr(d, "meeting_action", "none")
    if m is None:
        return None
    if action == "none":
        if not d.book_slot_id:
            return None
        action = "reschedule"             # a booked lead picking a slot moves the meeting, never books a second
    if action == "reschedule" and not d.book_slot_id:
        return None                       # new times are offered through the usual flow
    calendar = cal["calendar"]
    if d.needs_human:
        return f"asked to {action} the meeting; a person handles it"
    if calendar is None or not hasattr(calendar, "cancel" if action == "cancel" else "move") \
            or not m.get("event_id"):
        d.needs_human = True
        return f"asked to {action} the meeting; no calendar connected, a person changes it"
    if action == "cancel":
        try:
            calendar.cancel(m["event_id"])
        except Exception as exc:  # noqa: BLE001 - never say it is cancelled when it is not
            d.needs_human = True
            log.warning("Cancelling the meeting with %s failed: %s", email, exc)
            return f"cancelling failed ({exc}): a person cancels"
        _cancel(ap, m, by="lead", why="the lead asked by reply")
        FollowUps(ap.store.dir, clock=ap.wallclock).cancel(email, "meeting cancelled by the lead")
        book.save()
        return "cancelled the meeting"
    slot = slots.get(d.book_slot_id)
    if slot is None:
        d.needs_human = True
        return f"unknown slot {d.book_slot_id}: a person moves the meeting"
    old0, old1 = _ts(m["start"]), _ts(m["end"])
    try:
        buf = timedelta(minutes=cal["rules"].buffer_minutes)
        busy = [(b0, b1) for b0, b1 in calendar.busy(slot.start - buf, slot.end + buf)
                if not (b0 >= old0 and b1 <= old1)]          # the meeting being moved does not block itself
        if busy:
            d.needs_human = True
            return f"{slot.id} is no longer free: a person offers new times"
        info = calendar.move(m["event_id"], slot) or {}
    except Exception as exc:  # noqa: BLE001 - never confirm a move that did not happen
        d.needs_human = True
        log.warning("Moving the meeting with %s failed: %s", email, exc)
        return f"moving the meeting failed ({exc}): a person moves it"
    m.update(rescheduled_from=m["start"], start=slot.start.isoformat(), end=slot.end.isoformat(),
             status="rescheduled", rescheduled_at=now(), reminders_sent=[], thread=thread_from_reply(r),
             **({"link": info["link"]} if info.get("link") else {}))
    book.offers.pop(email, None)
    book.save()
    cal["busy"].append((slot.start, slot.end))
    ap.deals.set_next(email, "meeting", slot.start)
    ap.report.actions.append(f"{name}: moved the meeting with {email} to {slot.label(cal['rules'].host_timezone)}")
    ap._emit("meeting.rescheduled", name, email=email, start=slot.start.isoformat(), was=old0.isoformat())
    return f"moved to {slot.id}"
