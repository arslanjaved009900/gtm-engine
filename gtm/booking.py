"""Meeting booking: real free slots from the client's calendar, and the booking itself.

The Reply Handler never invents a time. When a calendar is connected (`booking` in autopilot.json
plus the calendar keys), each run reads the host's busy times, offers a few free slots that fall in
working hours for both sides, and books the slot a prospect accepts: a calendar event that invites
the prospect, with a video link. Without a calendar, any reply that proposes times waits for a person.

Calendars:
- Google: OAuth refresh token for the host's account (GOOGLE_CALENDAR_CLIENT_ID, _CLIENT_SECRET,
  _REFRESH_TOKEN; each can be per client with the _<CLIENT> suffix). Free/busy plus events.insert with a
  Meet link; Google emails the invite.
- Microsoft 365: MS_CALENDAR_CLIENT_ID, _CLIENT_SECRET, _REFRESH_TOKEN, _TENANT (default "common").
  getSchedule plus a Teams meeting; Outlook emails the invite.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Protocol
from zoneinfo import ZoneInfo

import httpx2 as httpx
from pydantic import BaseModel, Field

from gtm.leads import now
from gtm.providers.base import ProviderError

UTC = timezone.utc


class BookingRules(BaseModel):
    """`booking` in autopilot.json."""
    enabled: bool = False
    calendar: str = Field("google", description="'google' or 'microsoft'.")
    calendar_id: str = "primary"
    host_timezone: str = "America/New_York"
    working_hours: str = "09:00-17:00"        # may cross midnight, e.g. "18:00-02:00"
    working_days: list[int] = Field(default_factory=lambda: [0, 1, 2, 3, 4], description="0 = Monday.")
    meeting_minutes: int = 0                  # 0: the business profile's meeting length (or 30)
    buffer_minutes: int = 15
    min_notice_hours: int = 18
    days_ahead: int = 8
    max_meetings_per_day: int = 4
    offer_count: int = 3
    lead_hours: str = "08:30-18:00"           # a slot must also fall in these hours where the lead is
    title: str = ""                           # default: "<meeting type>: <company> <> <lead company>"
    hold_offers_hours: int = 72               # an offered slot stays bookable this long


@dataclass
class Slot:
    start: datetime          # UTC
    end: datetime

    @property
    def id(self) -> str:
        return self.start.strftime("%Y%m%dT%H%MZ")

    def label(self, tz: str) -> str:
        local = self.start.astimezone(ZoneInfo(tz))
        return f"{local:%a %-d %b}, {local:%-I:%M %p} {_tz_short(tz, local)}"


def _tz_short(tz: str, at: datetime) -> str:
    name = at.astimezone(ZoneInfo(tz)).tzname() or tz
    return name if not name.startswith(("+", "-")) else tz.split("/")[-1].replace("_", " ") + " time"


def _hm(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


def _overlaps(a0: datetime, a1: datetime, b0: datetime, b1: datetime) -> bool:
    return a0 < b1 and b0 < a1


def find_slots(busy: list[tuple[datetime, datetime]], rules: BookingRules, *, now_at: datetime,
               minutes: int, lead_tz: str | None = None, count: int | None = None,
               step_minutes: int = 30) -> list[Slot]:
    """Free slots in the host's working hours, clear of busy times by the buffer, at least the minimum
    notice ahead, no more than max_meetings_per_day on a day, and inside the lead's own hours when their
    zone is known. Spread across days: at most one offered slot per day until the days run out."""
    host = ZoneInfo(rules.host_timezone)
    lead = ZoneInfo(lead_tz) if lead_tz else None
    buf = timedelta(minutes=rules.buffer_minutes)
    earliest = now_at + timedelta(hours=rules.min_notice_hours)
    want = count or rules.offer_count
    by_day: dict[date, list[Slot]] = {}
    start_day = now_at.astimezone(host).date()
    for offset in range(rules.days_ahead + 1):
        day = start_day + timedelta(days=offset)
        if day.weekday() not in rules.working_days:
            continue
        h0, h1 = (_hm(x.strip()) for x in rules.working_hours.split("-"))
        w1 = datetime.combine(day + timedelta(days=1) if h1 <= h0 else day, h1, tzinfo=host)
        d0 = datetime.combine(day, time(0), tzinfo=host)          # the whole day, plus hours past midnight
        d1 = max(w1, datetime.combine(day + timedelta(days=1), time(0), tzinfo=host))
        day_busy = [(b0, b1) for b0, b1 in busy if d0 <= b0 < d1]
        if len(day_busy) >= rules.max_meetings_per_day:
            continue
        t = datetime.combine(day, h0, tzinfo=host)
        # Hours like "18:00-02:00" (a host in Asia meeting US leads) end the next morning.
        stop = datetime.combine(day + timedelta(days=1) if h1 <= h0 else day, h1, tzinfo=host)
        while t + timedelta(minutes=minutes) <= stop:
            s0, s1 = t.astimezone(UTC), (t + timedelta(minutes=minutes)).astimezone(UTC)
            t += timedelta(minutes=step_minutes)
            if s0 < earliest:
                continue
            if any(_overlaps(s0 - buf, s1 + buf, b0, b1) for b0, b1 in busy):
                continue
            if lead is not None:
                l0, l1 = (_hm(x.strip()) for x in rules.lead_hours.split("-"))
                ls, le = s0.astimezone(lead), s1.astimezone(lead)
                if ls.weekday() >= 5 or ls.time() < l0 or le.time() > l1 or le.date() != ls.date():
                    continue
            by_day.setdefault(day, []).append(Slot(s0, s1))
    days = sorted(by_day)
    # One per day first (morning and afternoon alternate so people get a choice), then fill up.
    out: list[Slot] = []
    for i, d in enumerate(days):
        options = by_day[d]
        out.append(options[0] if i % 2 == 0 else options[len(options) // 2])
        if len(out) == want:
            return out
    rest = [s for d in days for s in by_day[d] if s not in out]
    return (out + rest)[:want]


# --------------------------------------------------------------------------- calendars
class Calendar(Protocol):
    def busy(self, start: datetime, end: datetime) -> list[tuple[datetime, datetime]]: ...

    def book(self, slot: Slot, *, title: str, description: str, attendee: str) -> dict: ...

    # Optional (the meeting care in gtm/meetings.py checks with hasattr):
    #   event(event_id) -> {"status": "confirmed"|"cancelled", "start", "end", "attendees": {email: response}}
    #                      or None when the event was deleted
    #   move(event_id, slot) -> dict      cancel(event_id) -> None


def _ts(s: str) -> datetime:
    """ISO time from any calendar API: 'Z' or an offset, any fraction of a second (Graph sends 7 digits),
    no zone meaning UTC (Graph's getSchedule answers in the UTC we ask for)."""
    s = re.sub(r"\.\d+", "", s.strip()).replace("Z", "+00:00")
    dt = datetime.fromisoformat(s)
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


class _OAuth:
    def __init__(self, token_url: str, client_id: str, client_secret: str, refresh_token: str,
                 http: httpx.Client | None = None, scope: str = ""):
        self.token_url, self.client_id, self.client_secret = token_url, client_id, client_secret
        self.refresh_token, self.scope = refresh_token, scope
        self.http = http or httpx.Client(timeout=30)
        self._token, self._exp = "", datetime.min.replace(tzinfo=UTC)

    def token(self) -> str:
        if self._token and datetime.now(UTC) < self._exp:
            return self._token
        data = {"grant_type": "refresh_token", "refresh_token": self.refresh_token,
                "client_id": self.client_id, "client_secret": self.client_secret,
                **({"scope": self.scope} if self.scope else {})}
        r = self.http.post(self.token_url, data=data)
        if r.status_code >= 400:
            raise ProviderError(f"Calendar sign-in failed ({r.status_code}): {r.text[:200]}")
        body = r.json()
        self._token = body["access_token"]
        self._exp = datetime.now(UTC) + timedelta(seconds=int(body.get("expires_in", 3600)) - 120)
        return self._token

    def call(self, method: str, url: str, *, missing_ok: bool = False, headers: dict | None = None,
             **kw) -> dict | None:
        """One API call. With `missing_ok`, a deleted or unknown item (404, 410) returns None."""
        r = self.http.request(method, url, headers={"Authorization": f"Bearer {self.token()}", **(headers or {})},
                              **kw)
        if missing_ok and r.status_code in (404, 410):
            return None
        if r.status_code >= 400:
            raise ProviderError(f"Calendar {method} {url.split('?')[0]} failed ({r.status_code}): {r.text[:300]}")
        return r.json() if r.content else {}


class GoogleCalendar:
    API = "https://www.googleapis.com/calendar/v3"

    def __init__(self, client_id: str, client_secret: str, refresh_token: str, calendar_id: str = "primary",
                 http: httpx.Client | None = None):
        self.auth = _OAuth("https://oauth2.googleapis.com/token", client_id, client_secret, refresh_token, http)
        self.calendar_id = calendar_id

    def busy(self, start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
        data = self.auth.call("POST", f"{self.API}/freeBusy", json={
            "timeMin": start.astimezone(UTC).isoformat(), "timeMax": end.astimezone(UTC).isoformat(),
            "items": [{"id": self.calendar_id}]})
        cal = (data.get("calendars") or {}).get(self.calendar_id) or {}
        if cal.get("errors"):
            raise ProviderError(f"Google free/busy: {cal['errors']}")
        return [(_ts(b["start"]), _ts(b["end"])) for b in cal.get("busy") or []]

    def book(self, slot: Slot, *, title: str, description: str, attendee: str) -> dict:
        body = {"summary": title, "description": description,
                "start": {"dateTime": slot.start.isoformat()}, "end": {"dateTime": slot.end.isoformat()},
                "attendees": [{"email": attendee}],
                "conferenceData": {"createRequest": {"requestId": f"gtm-{slot.id}-{abs(hash(attendee)) % 10**8}",
                                                     "conferenceSolutionKey": {"type": "hangoutsMeet"}}}}
        ev = self.auth.call("POST", f"{self.API}/calendars/{self.calendar_id}/events"
                                    "?sendUpdates=all&conferenceDataVersion=1", json=body)
        return {"event_id": ev.get("id", ""), "link": ev.get("hangoutLink") or ev.get("htmlLink", "")}

    def _event_url(self, event_id: str) -> str:
        from urllib.parse import quote
        return f"{self.API}/calendars/{self.calendar_id}/events/{quote(event_id, safe='')}"

    def event(self, event_id: str) -> dict | None:
        """The booked event as it is now, or None when it was deleted."""
        ev = self.auth.call("GET", self._event_url(event_id), missing_ok=True)
        if ev is None:
            return None
        return {"status": "cancelled" if ev.get("status") == "cancelled" else "confirmed",
                "start": _ts((ev.get("start") or {}).get("dateTime") or "1970-01-01T00:00:00Z"),
                "end": _ts((ev.get("end") or {}).get("dateTime") or "1970-01-01T00:00:00Z"),
                "attendees": {(a.get("email") or "").lower(): a.get("responseStatus", "needsAction")
                              for a in ev.get("attendees") or []}}

    def move(self, event_id: str, slot: Slot) -> dict:
        """Move the event to another slot; Google emails the attendee the new time."""
        ev = self.auth.call("PATCH", self._event_url(event_id) + "?sendUpdates=all", json={
            "start": {"dateTime": slot.start.isoformat()}, "end": {"dateTime": slot.end.isoformat()}}) or {}
        return {"event_id": ev.get("id", event_id), "link": ev.get("hangoutLink") or ev.get("htmlLink", "")}

    def cancel(self, event_id: str) -> None:
        """Delete the event; Google emails the attendee a cancellation. Already gone is fine."""
        self.auth.call("DELETE", self._event_url(event_id) + "?sendUpdates=all", missing_ok=True)


class MicrosoftCalendar:
    API = "https://graph.microsoft.com/v1.0"

    def __init__(self, client_id: str, client_secret: str, refresh_token: str, tenant: str = "common",
                 mailbox: str = "", http: httpx.Client | None = None):
        self.auth = _OAuth(f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token", client_id,
                           client_secret, refresh_token, http,
                           scope="offline_access Calendars.ReadWrite User.Read")
        self.mailbox = mailbox

    def _me(self) -> str:
        return f"{self.API}/users/{self.mailbox}" if self.mailbox else f"{self.API}/me"

    def busy(self, start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
        who = self.mailbox or self.auth.call("GET", f"{self.API}/me").get("mail", "")
        fmt = "%Y-%m-%dT%H:%M:%S"
        data = self.auth.call("POST", f"{self._me()}/calendar/getSchedule", json={
            "schedules": [who], "availabilityViewInterval": 15,
            "startTime": {"dateTime": start.astimezone(UTC).strftime(fmt), "timeZone": "UTC"},
            "endTime": {"dateTime": end.astimezone(UTC).strftime(fmt), "timeZone": "UTC"}})
        out = []
        for sched in data.get("value") or []:
            for item in sched.get("scheduleItems") or []:
                if item.get("status") in ("free", "workingElsewhere"):
                    continue
                out.append((_ts(item["start"]["dateTime"]), _ts(item["end"]["dateTime"])))
        return out

    def book(self, slot: Slot, *, title: str, description: str, attendee: str) -> dict:
        ev = self.auth.call("POST", f"{self._me()}/events", json={
            "subject": title, "body": {"contentType": "text", "content": description},
            "start": {"dateTime": slot.start.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": "UTC"},
            "end": {"dateTime": slot.end.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": "UTC"},
            "attendees": [{"emailAddress": {"address": attendee}, "type": "required"}],
            "isOnlineMeeting": True, "onlineMeetingProvider": "teamsForBusiness"})
        return {"event_id": ev.get("id", ""), "link": (ev.get("onlineMeeting") or {}).get("joinUrl")
                or ev.get("webLink", "")}

    def event(self, event_id: str) -> dict | None:
        """The booked event as it is now (times in UTC), or None when it was deleted."""
        ev = self.auth.call("GET", f"{self._me()}/events/{event_id}", missing_ok=True,
                            headers={"Prefer": 'outlook.timezone="UTC"'})
        if ev is None:
            return None
        responses = {"accepted": "accepted", "declined": "declined", "tentativelyAccepted": "tentative"}
        return {"status": "cancelled" if ev.get("isCancelled") else "confirmed",
                "start": _ts((ev.get("start") or {}).get("dateTime") or "1970-01-01T00:00:00"),
                "end": _ts((ev.get("end") or {}).get("dateTime") or "1970-01-01T00:00:00"),
                "attendees": {((a.get("emailAddress") or {}).get("address") or "").lower():
                              responses.get((a.get("status") or {}).get("response", ""), "needsAction")
                              for a in ev.get("attendees") or []}}

    def move(self, event_id: str, slot: Slot) -> dict:
        """Move the event to another slot; Outlook sends the attendee the update."""
        ev = self.auth.call("PATCH", f"{self._me()}/events/{event_id}", json={
            "start": {"dateTime": slot.start.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": "UTC"},
            "end": {"dateTime": slot.end.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": "UTC"}}) or {}
        return {"event_id": ev.get("id", event_id), "link": (ev.get("onlineMeeting") or {}).get("joinUrl")
                or ev.get("webLink", "")}

    def cancel(self, event_id: str) -> None:
        """Cancel the event; Outlook sends the attendee a cancellation. Already gone is fine."""
        self.auth.call("POST", f"{self._me()}/events/{event_id}/cancel", missing_ok=True,
                       json={"comment": "Cancelled at your request."})


def calendar_from_env(rules: BookingRules, client: str) -> Calendar | None:
    """The client's calendar, or None when its keys are not set."""
    from gtm.config import secret

    def get(name: str) -> str:
        try:
            return secret(name, client)
        except ValueError:
            return ""
    if rules.calendar == "microsoft":
        cid, cs, rt = (get(f"MS_CALENDAR_{k}") for k in ("CLIENT_ID", "CLIENT_SECRET", "REFRESH_TOKEN"))
        if cid and cs and rt:
            return MicrosoftCalendar(cid, cs, rt, tenant=get("MS_CALENDAR_TENANT") or "common",
                                     mailbox=get("MS_CALENDAR_MAILBOX"))
        return None
    cid, cs, rt = (get(f"GOOGLE_CALENDAR_{k}") for k in ("CLIENT_ID", "CLIENT_SECRET", "REFRESH_TOKEN"))
    return GoogleCalendar(cid, cs, rt, calendar_id=rules.calendar_id) if cid and cs and rt else None


# --------------------------------------------------------------------------- offers and meetings
TIME_RE = re.compile(r"\b(\d{1,2}(:\d{2})?\s?(am|pm|a\.m\.|p\.m\.)|\d{1,2}:\d{2})\b", re.I)


def mentions_times(text: str) -> bool:
    """True when an answer names clock times; used to stop invented slots when no calendar is connected."""
    return bool(TIME_RE.search(text or ""))


class MeetingBook:
    """Offered slots per lead and the meetings booked: `meetings.json` in the client folder."""

    def __init__(self, client_dir: Path):
        self.path = client_dir / "meetings.json"
        data = json.loads(self.path.read_text()) if self.path.exists() else {}
        self.offers: dict[str, dict] = data.get("offers", {})
        self.meetings: list[dict] = data.get("meetings", [])

    def save(self) -> None:
        self.path.write_text(json.dumps({"offers": self.offers, "meetings": self.meetings}, indent=2))

    def offer(self, email: str, slots: list[Slot]) -> None:
        self.offers[email.lower()] = {"at": now(), "slots": [{"id": s.id, "start": s.start.isoformat(),
                                                              "end": s.end.isoformat()} for s in slots]}
        self.save()

    def offered(self, email: str, max_age_hours: int) -> list[Slot]:
        o = self.offers.get(email.lower())
        if not o:
            return []
        if datetime.fromisoformat(o["at"]) < datetime.now(UTC) - timedelta(hours=max_age_hours):
            return []
        return [Slot(_ts(s["start"]), _ts(s["end"])) for s in o["slots"]]

    def booked(self, email: str) -> dict | None:
        for m in reversed(self.meetings):
            if m["email"] == email.lower() and m["status"] in ("booked", "rescheduled"):
                return m
        return None

    def add(self, email: str, slot: Slot, info: dict, *, campaign: str, title: str,
            thread: dict | None = None) -> dict:
        """A booked meeting. `thread` is the conversation it came from ({reply_to_id, eaccount, subject,
        channel}), so reminders and changes are answered in the same thread."""
        m = {"email": email.lower(), "campaign": campaign, "title": title, "start": slot.start.isoformat(),
             "end": slot.end.isoformat(), "status": "booked", "booked_at": now(), **info,
             **({"thread": thread} if thread else {}), "reminders_sent": []}
        self.meetings.append(m)
        self.offers.pop(email.lower(), None)
        self.save()
        return m

    def upcoming(self, at: datetime, days: int = 14) -> list[dict]:
        """Booked (or moved) meetings that start between now and `days` ahead."""
        until = at + timedelta(days=days)
        return [m for m in self.meetings if m["status"] in ("booked", "rescheduled")
                and at < _ts(m["start"]) <= until]

    def ended_unanswered(self, at: datetime) -> list[dict]:
        """Booked meetings that have ended and still need 'did they show up?'."""
        return [m for m in self.meetings if m["status"] in ("booked", "rescheduled") and _ts(m["end"]) <= at]


# --------------------------------------------------------------------------- connecting a calendar
GOOGLE_SCOPES = "https://www.googleapis.com/auth/calendar.events https://www.googleapis.com/auth/calendar.freebusy"
MS_SCOPES = "offline_access Calendars.ReadWrite User.Read"


def connect_url(provider: str, client_id: str, redirect_uri: str, state: str, tenant: str = "common") -> str:
    """The sign-in page for the host's calendar account (`gtm calendar-connect`)."""
    from urllib.parse import urlencode
    if provider == "google":
        return "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode({
            "client_id": client_id, "redirect_uri": redirect_uri, "response_type": "code",
            "scope": GOOGLE_SCOPES, "access_type": "offline", "prompt": "consent", "state": state})
    if provider == "microsoft":
        return f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/authorize?" + urlencode({
            "client_id": client_id, "redirect_uri": redirect_uri, "response_type": "code",
            "response_mode": "query", "scope": MS_SCOPES, "prompt": "consent", "state": state})
    raise ValueError(f"Unknown calendar {provider!r}: use google or microsoft.")


def exchange_code(provider: str, client_id: str, client_secret: str, code: str, redirect_uri: str,
                  tenant: str = "common", http: httpx.Client | None = None) -> str:
    """Trade the sign-in code for the refresh token the engine keeps (never stored by this command)."""
    url = "https://oauth2.googleapis.com/token" if provider == "google" \
        else f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
    data = {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri,
            "client_id": client_id, "client_secret": client_secret,
            **({"scope": MS_SCOPES} if provider == "microsoft" else {})}
    r = (http or httpx.Client(timeout=30)).post(url, data=data)
    if r.status_code >= 400:
        raise ProviderError(f"Calendar sign-in failed ({r.status_code}): {r.text[:300]}")
    token = r.json().get("refresh_token")
    if not token:
        raise ProviderError("The calendar returned no refresh token. For Google, remove the app's access at "
                            "myaccount.google.com/permissions and run this again (prompt=consent needs a fresh grant).")
    return token
