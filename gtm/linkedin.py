"""LinkedIn channel: invitations, messages and replies through Unipile, run once per autopilot run.

Per lead (keyed by email, in campaigns/<c>/linkedin_state.json):

    queued -> invited -> accepted -> messaged -> followed_up        (any of them -> replied | stopped)
    skipped: no LinkedIn profile URL, or the profile could not be found

- Invite `invite_after_days` after the first email went out (the lead's upload to the email campaign, once
  sending is active); in a LinkedIn-only campaign, as soon as the lead is ready.
- First message `message_after_accept_days` after they accept (at once when they were already connected),
  one follow-up `followup_after_days` later if they have not answered.
- Leads are spread over the campaign's accounts and stay on the account that invited them.

Limits are in code and the client can only tighten them: per account and day at most 25 invites and 50
messages (and never more than the account's own setting), only in the account's working hours, Monday to
Friday in its time zone, a share of the day per run with random gaps, and 48 hours of rest whenever
LinkedIn pushes back (invitations only, when the push-back is LinkedIn's invitation limit). Unipile's own
rate limiter (429) only ends the account's work for that run. A message the account owner wrote by hand stops the lead: the engine never writes to
someone the owner is already talking to.

Replies go through the Reply Handler like email replies (campaigns/<c>/replies.jsonl with
"channel": "linkedin"), so knowledge answers, booking, the pipeline and follow-ups work the same. Answers
in send mode go back in the same chat; drafts wait for a person, and rows the app marks "approved" are
sent here. A reply on any channel stops every LinkedIn step for that lead; a LinkedIn reply stops the
lead's emails; unsubscribes and "not interested" stop all channels for the client (suppression.txt).

Files the app writes: linkedin/accounts.json, campaigns/<c>/channels.json. Files written here:
linkedin/state.json (accounts), campaigns/<c>/linkedin_state.json (leads), campaigns/<c>/linkedin_copy.json
(by the Copywriter; the app may edit it and set approved).
"""

from __future__ import annotations

import json
import logging
import math
import os
import random
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from gtm.leads import Lead, LeadStore, contact_key, jsonl_lines, now, remember_images
from gtm.providers.unipile import (CannotInviteYet, Disconnected, InviteLimit, NotFound, PushBack, Throttled, Unipile,
                                   UnipileError, public_identifier, trim_note)

log = logging.getLogger(__name__)

HARD_MAX_INVITES = 25            # per account per day, whatever the settings say
HARD_MAX_MESSAGES = 50
DEFAULT_INVITES = 10
DEFAULT_MESSAGES = 20
# Light touches used by sequence trees (gtm/sequence.py): profile visits, follows and post likes have their
# own, conservative daily caps per account.
HARD_MAX_VISITS = 40
HARD_MAX_FOLLOWS = 20
HARD_MAX_LIKES = 20
# The Signal Scout (gtm/signals.py) reads LinkedIn through the same accounts: its searches (every search,
# post list and reactions/comments page is one call) and the profiles it reads have their own daily caps per
# account, shared by every agent that uses the account.
DEFAULT_SEARCHES = 30
HARD_MAX_SEARCHES = 60
DEFAULT_PROFILE_READS = 30
HARD_MAX_PROFILE_READS = 60
# action kind -> (today's counter in linkedin/state.json, the account's daily setting)
KINDS = {"invite": ("invites_today", "daily_invites"), "message": ("messages_today", "daily_messages"),
         "visit": ("visits_today", "daily_visits"), "follow": ("follows_today", "daily_follows"),
         "like": ("likes_today", "daily_likes"), "search": ("searches_today", "daily_searches"),
         "profile": ("profiles_today", "daily_profile_reads")}
DEFAULT_HOURS = "09:00-18:00"
PAUSE_HOURS = 48                 # rest after LinkedIn pushes back
INVITE_EXPIRE_DAYS = 30          # an invitation not accepted by then ends the lead's LinkedIn steps
GAP_SECONDS = (20.0, 75.0)       # random wait between two actions in a run
MAX_SLEEP_PER_RUN = 600.0        # the run's other steps must not wait on LinkedIn
FIRST_POLL_DAYS = 3
CHANNEL_DEFAULTS = {"email": {"enabled": True},
                    "linkedin": {"enabled": False, "accounts": [], "invite_after_days": 1,
                                 "message_after_accept_days": 1, "followup_after_days": 4, "invite_note": True}}
DONE = {"replied", "stopped", "skipped"}
TALKING = {"invited", "accepted", "messaged", "followed_up", "replied"}
NOT_A_REPLY = {"out_of_office", "bounce_or_auto"}
UTC = timezone.utc


# --------------------------------------------------------------------------- files
def _load(path: Path, default):
    try:
        return json.loads(path.read_text()) if path.exists() else default
    except ValueError:
        log.warning("Ignoring unreadable %s", path)
        return default


def _save(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    os.replace(tmp, path)


def _at(value) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def _iso(t: datetime) -> str:
    return t.astimezone(UTC).isoformat(timespec="seconds")


def channels(campaign_dir: Path) -> dict:
    """campaigns/<c>/channels.json with defaults. A missing file means email only."""
    raw = _load(Path(campaign_dir) / "channels.json", {})
    raw = raw if isinstance(raw, dict) else {}
    return {k: {**v, **(raw.get(k) if isinstance(raw.get(k), dict) else {})} for k, v in CHANNEL_DEFAULTS.items()}


def linkedin_enabled(campaign_dir: Path) -> bool:
    return bool(channels(campaign_dir)["linkedin"].get("enabled"))


def email_enabled(campaign_dir: Path) -> bool:
    return bool(channels(campaign_dir)["email"].get("enabled", True))


def load_copy(campaign_dir: Path) -> dict:
    return _load(Path(campaign_dir) / "linkedin_copy.json", {})


def copy_approved(campaign_dir: Path) -> bool:
    return bool(load_copy(campaign_dir).get("approved"))


def edited_by_person(copy: dict) -> bool:
    """A person changed the messages in the app (it records `edited_by` and clears `approved`): only a person
    may approve them again, whatever the autopilot's reviewer mode."""
    who = str(copy.get("edited_by") or "").strip()
    return bool(who) and who not in ("autopilot", "copywriter")


def save_copy(campaign_dir: Path, copy, issues: list) -> None:
    """Written by the Copywriter; a new version always waits for approval again."""
    old = load_copy(campaign_dir)
    _save(Path(campaign_dir) / "linkedin_copy.json", {
        "invite_note": copy.invite_note, "message_1": copy.message_1, "message_2": copy.message_2,
        **{f"message_{i}": text for i, text in enumerate(getattr(copy, "extra_messages", None) or [], start=3)},
        "approved": False, "claims": [c.model_dump() for c in copy.claims],
        "notes_for_reviewer": copy.notes_for_reviewer, "issues": [i.model_dump() for i in issues],
        "version": int(old.get("version") or 0) + 1, "written_at": now()})


def _zone(name: str, default: str = "America/New_York") -> str:
    try:
        ZoneInfo(name)
        return name
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        return default


def accounts(client_dir: Path, default_tz: str = "America/New_York") -> list[dict]:
    """linkedin/accounts.json (written by the app), with defaults and the hard caps applied."""
    raw = _load(Path(client_dir) / "linkedin" / "accounts.json", [])
    raw = raw.get("accounts", []) if isinstance(raw, dict) else raw
    out = []
    for a in raw if isinstance(raw, list) else []:
        if not isinstance(a, dict) or not a.get("account_id"):
            continue

        def cap(key: str, default: int, hard: int) -> int:
            try:
                return max(0, min(int(a.get(key) if a.get(key) is not None else default), hard))
            except (TypeError, ValueError):
                return default
        out.append({"account_id": str(a["account_id"]), "name": str(a.get("name") or a["account_id"]),
                    "daily_invites": cap("daily_invites", DEFAULT_INVITES, HARD_MAX_INVITES),
                    "daily_messages": cap("daily_messages", DEFAULT_MESSAGES, HARD_MAX_MESSAGES),
                    "daily_visits": cap("daily_visits", HARD_MAX_VISITS, HARD_MAX_VISITS),
                    "daily_follows": cap("daily_follows", HARD_MAX_FOLLOWS, HARD_MAX_FOLLOWS),
                    "daily_likes": cap("daily_likes", HARD_MAX_LIKES, HARD_MAX_LIKES),
                    "daily_searches": cap("daily_searches", DEFAULT_SEARCHES, HARD_MAX_SEARCHES),
                    "daily_profile_reads": cap("daily_profile_reads", DEFAULT_PROFILE_READS, HARD_MAX_PROFILE_READS),
                    "timezone": _zone(a.get("timezone") or default_tz, _zone(default_tz)),
                    "working_hours": a.get("working_hours") or DEFAULT_HOURS,
                    "enabled": bool(a.get("enabled", True))})
    return out


def available(client_dir: Path) -> bool:
    """The client has at least one enabled LinkedIn account."""
    return any(a["enabled"] for a in accounts(client_dir))


def plan_channels(client_dir: Path, campaign: str, chosen: str) -> bool:
    """The Strategist proposed LinkedIn for a new campaign: write channels.json, only if the app has not."""
    path = Path(client_dir) / "campaigns" / campaign / "channels.json"
    if chosen != "email+linkedin" or path.exists() or not available(client_dir):
        return False
    _save(path, {"email": {"enabled": True}, "linkedin": {**CHANNEL_DEFAULTS["linkedin"], "enabled": True}})
    return True


# --------------------------------------------------------------------------- working hours
def _window(hours: str) -> tuple[int, int]:
    try:
        a, b = (x.strip() for x in hours.split("-"))
        return int(a[:2]) * 60 + int(a[3:5]), int(b[:2]) * 60 + int(b[3:5])
    except (ValueError, IndexError):
        return 9 * 60, 18 * 60


def in_hours(acc: dict, at: datetime) -> bool:
    """Inside the account's working hours, Monday to Friday, in its own time zone. A window may cross
    midnight; it belongs to the day it starts on."""
    local = at.astimezone(ZoneInfo(acc["timezone"]))
    start, end = _window(acc["working_hours"])
    minute = local.hour * 60 + local.minute
    if start <= end:
        return local.weekday() < 5 and start <= minute < end
    if minute >= start:
        return local.weekday() < 5
    return minute < end and (local - timedelta(days=1)).weekday() < 5


def hours_left(acc: dict, at: datetime) -> float:
    """Hours left in today's window (at least 1): how many hourly runs still share the day's budget."""
    local = at.astimezone(ZoneInfo(acc["timezone"]))
    start, end = _window(acc["working_hours"])
    minute = local.hour * 60 + local.minute
    left = (end - minute) % (24 * 60) if start > end or minute < end else 0
    return max(1.0, left / 60)


# --------------------------------------------------------------------------- account state
class AccountBook:
    """linkedin/state.json: status and today's counts per account (the day is the account's own)."""

    def __init__(self, client_dir: Path):
        self.path = Path(client_dir) / "linkedin" / "state.json"
        self.data: dict = _load(self.path, {})

    def entry(self, acc: dict, at: datetime) -> dict:
        e = self.data.setdefault(acc["account_id"], {})
        for k, v in (("status", "ok"), ("paused_until", ""), ("reason", ""), ("day", ""), ("invites_today", 0),
                     ("messages_today", 0), ("last_action_at", "")):
            e.setdefault(k, v)
        day = at.astimezone(ZoneInfo(acc["timezone"])).date().isoformat()
        if e["day"] != day:
            e.update(day=day, invites_today=0, messages_today=0)
            for counter, _ in KINDS.values():
                if counter in e:
                    e[counter] = 0
        if e["status"] == "paused" and (_at(e["paused_until"]) or at) <= at:
            e.update(status="ok", paused_until="", reason="")
        if e.get("invites_paused_until") and (_at(e["invites_paused_until"]) or at) <= at:
            e.pop("invites_paused_until")
        if e.get("searches_paused_until") and (_at(e["searches_paused_until"]) or at) <= at:
            e.pop("searches_paused_until")
        return e

    def left(self, acc: dict, kind: str, at: datetime) -> int:
        e = self.entry(acc, at)
        if kind == "invite" and e.get("invites_paused_until"):
            return 0
        if kind in ("search", "profile") and e.get("searches_paused_until"):
            return 0
        counter, setting = KINDS.get(kind, KINDS["message"])
        return max(0, int(acc.get(setting, 0)) - int(e.get(counter, 0)))

    def record(self, acc: dict, kind: str, at: datetime) -> None:
        e = self.entry(acc, at)
        counter = KINDS.get(kind, KINDS["message"])[0]
        e[counter] = int(e.get(counter, 0)) + 1
        e["last_action_at"] = _iso(at)

    def pause(self, acc: dict, reason: str, at: datetime) -> None:
        self.entry(acc, at).update(status="paused", paused_until=_iso(at + timedelta(hours=PAUSE_HOURS)),
                                   reason=reason[:300])

    def pause_invites(self, acc: dict, reason: str, at: datetime) -> None:
        """LinkedIn's invitation limit: no invitations for PAUSE_HOURS; messages go on."""
        self.entry(acc, at).update(invites_paused_until=_iso(at + timedelta(hours=PAUSE_HOURS)),
                                   reason=reason[:300])

    def pause_searches(self, acc: dict, reason: str, at: datetime) -> None:
        """LinkedIn's search limit: no signal searches for PAUSE_HOURS; invitations and messages go on."""
        self.entry(acc, at).update(searches_paused_until=_iso(at + timedelta(hours=PAUSE_HOURS)),
                                   reason=reason[:300])

    def disconnect(self, acc: dict, reason: str, at: datetime) -> None:
        self.entry(acc, at).update(status="disconnected", paused_until="", reason=reason[:300])

    def save(self) -> None:
        _save(self.path, self.data)


# --------------------------------------------------------------------------- copy
def render(template: str, lead: Lead, sender_first: str, fallbacks: dict[str, str],
           sender_company: str = "") -> str:
    """Fill the placeholders the emails use. A missing value takes the variable's fallback, else nothing."""
    from gtm.checks import VAR_RE
    from gtm.signals import signal_line
    values = {"first_name": lead.first_name, "last_name": lead.surname, "company_name": lead.company_name,
              "title": lead.title, "sender_first_name": sender_first, "sender_company": sender_company,
              "signal_line": signal_line(lead),
              **{k: v for k, v in lead.variables.items() if v}}
    text = VAR_RE.sub(lambda m: values.get(m.group(1)) or fallbacks.get(m.group(1), ""), template or "")
    text = re.sub(r"[ \t]+([,.!?])", r"\1", re.sub(r"[ \t]{2,}", " ", text))
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip().lower()


def _mine(m: dict) -> bool:
    return m.get("is_sender") in (1, True, "1", "true")


# --------------------------------------------------------------------------- the run
class LinkedInRunner:
    def __init__(self, ap, client: Unipile | None = None, sleep=time.sleep, rng: random.Random | None = None):
        self.ap, self.store, self.dir = ap, ap.store, ap.store.dir
        self.client = client
        self.sleep, self.rng = sleep, rng or random.Random()
        self.slept = 0.0
        self.counts = {"invites": 0, "messages": 0, "accepted": 0, "replies": 0, "answers": 0}
        self.states: dict[str, dict] = {}
        self.throttled: set[str] = set()           # accounts Unipile's rate limiter stopped this run
        self._cal = None
        self._lead_cache: dict[str, dict[str, Lead]] = {}
        self._text_cache: dict[str, tuple[dict, str]] = {}

    # ----- helpers --------------------------------------------------------------
    def now(self) -> datetime:
        return self.ap.wallclock()

    def _cdir(self, name: str) -> Path:
        return self.dir / "campaigns" / name

    def _state(self, name: str) -> dict:
        if name not in self.states:
            self.states[name] = _load(self._cdir(name) / "linkedin_state.json", {})
        return self.states[name]

    def _save_state(self, name: str) -> None:
        _save(self._cdir(name) / "linkedin_state.json", self.states[name])

    def _leads(self, name: str) -> dict[str, Lead]:
        if name not in self._lead_cache:
            self._lead_cache[name] = {contact_key(x): x for x in LeadStore(self._cdir(name)).load() if contact_key(x)}
        return self._lead_cache[name]

    def _wait(self, text: str) -> None:
        self.ap.report.waiting.append(text)

    def _brief_name(self, name: str) -> str:
        return (self.store.read_brief(name) or {}).get("name", name)

    # ----- entry ----------------------------------------------------------------
    def prepare(self, wanted: list[str]) -> bool:
        """Accounts, the Unipile client and the account book. False (with a plain ask in the run report
        when `wanted` names campaigns that need LinkedIn) when LinkedIn cannot run now."""
        self.accts = {a["account_id"]: a for a in accounts(self.dir, self.ap.cfg.booking.host_timezone)}
        if not any(a["enabled"] for a in self.accts.values()):
            if wanted:
                self._wait("a LinkedIn account: connect one in Settings → Integrations to run LinkedIn in "
                           + ", ".join(wanted))
            return False
        if self.client is None:
            self.client = Unipile.from_env(self.store.client)
        if self.client is None:
            if wanted:
                self._wait("the Layveo team to finish the LinkedIn set-up (the LinkedIn service key is not "
                           "saved yet), to run LinkedIn")
            return False
        self.book = AccountBook(self.dir)
        return True

    def run(self) -> None:
        from gtm.sequence import present as has_tree
        # A campaign with an outreach tree (sequence.json) is run by gtm/sequence.py; here it only gets
        # replies, stops and acceptances like every other tracked campaign.
        enabled = [n for n in self.ap.campaigns() if linkedin_enabled(self._cdir(n)) and not has_tree(self._cdir(n))]
        tracked = [n for n in self.ap.campaigns() if (self._cdir(n) / "linkedin_state.json").exists()]
        if not enabled and not tracked:
            return
        if not self.prepare(enabled):
            return
        from gtm import activity
        activity.step("operator", "Working on LinkedIn")
        try:
            self._check_accounts()
            for name in enabled:
                self._queue(name)
            for name in sorted(set(enabled) | set(tracked)):
                self._sync_stops(name)
            for acc in self._usable(outreach=False):
                self._poll(acc)
            self._send_answers()
            self._outreach(enabled)
        finally:
            for name in self.states:
                self._save_state(name)
            self.book.save()
            self._summary()
            self.ap.__dict__["linkedin_slept"] = self.slept

    def _summary(self) -> None:
        c = self.counts
        parts = [f"{c['invites']} invitations", f"{c['messages']} messages", f"{c['answers']} answers"]
        if any(c.values()):
            self.ap.report.actions.append("LinkedIn: sent " + ", ".join(parts) + f"; {c['accepted']} accepted, "
                                          f"{c['replies']} replies")
        for acc in self.accts.values():
            e = self.book.data.get(acc["account_id"]) or {}
            if e.get("status") == "paused":
                self._wait(f"LinkedIn account {acc['name']} to rest until {e['paused_until'][:16].replace('T', ' ')} "
                           f"UTC (LinkedIn pushed back: {e.get('reason', '')[:120]})")
            elif e.get("status") == "disconnected":
                self._wait(f"a person to reconnect LinkedIn account {acc['name']} in Settings → Integrations")
            elif e.get("invites_paused_until"):
                self._wait(f"LinkedIn account {acc['name']} to send invitations again after "
                           f"{e['invites_paused_until'][:16].replace('T', ' ')} UTC (LinkedIn's invitation limit)")

    def _check_accounts(self) -> None:
        """Signed out in Unipile: mark disconnected; signed in again: back to ok."""
        t = self.now()
        for acc in self.accts.values():
            if not acc["enabled"]:
                continue
            e = self.book.entry(acc, t)
            try:
                status = Unipile.account_status(self.client.account(acc["account_id"]))
            except Disconnected as exc:
                status = "disconnected"
                e["reason"] = str(exc)[:200]
            except UnipileError as exc:
                log.warning("Could not read LinkedIn account %s: %s", acc["name"], exc)
                continue
            if status == "disconnected" and e["status"] != "disconnected":
                self.book.disconnect(acc, "signed out of LinkedIn", t)
                self.ap.report.actions.append(f"LinkedIn account {acc['name']} is disconnected")
            elif status == "ok" and e["status"] == "disconnected":
                e.update(status="ok", reason="")

    def _usable(self, outreach: bool = True) -> list[dict]:
        """Enabled accounts that are ok (and, for sending, inside their working hours)."""
        t = self.now()
        out = []
        for acc in self.accts.values():
            if not acc["enabled"] or self.book.entry(acc, t)["status"] != "ok" or acc["account_id"] in self.throttled:
                continue
            if outreach and not in_hours(acc, t):
                continue
            out.append(acc)
        return out

    def _campaign_accounts(self, name: str) -> list[dict]:
        from gtm.agentspec import linkedin_accounts
        chosen = channels(self._cdir(name))["linkedin"].get("accounts") or []
        only = linkedin_accounts(self._cdir(name))     # an agent's chosen senders ([] = all)
        if only:
            chosen = [a for a in chosen if a in only] or only
        return [a for a in self.accts.values() if a["enabled"] and (not chosen or a["account_id"] in chosen)
                and (self.book.data.get(a["account_id"]) or {}).get("status") != "disconnected"]

    # ----- 1. queue ---------------------------------------------------------------
    def _queue(self, name: str) -> None:
        """Add the campaign's ready leads: after their first email, or at once when LinkedIn runs alone."""
        from gtm.operator import LaunchRecord
        from gtm.agentspec import ContactGate
        cdir, st, t = self._cdir(name), self._state(name), self.now()
        gate = ContactGate(cdir)
        li = channels(cdir)["linkedin"]
        email_on = email_enabled(cdir)
        active = LaunchRecord(cdir).load().get("status") == "active"
        pool = self._campaign_accounts(name)
        load = {a["account_id"]: 0 for a in pool}
        for v in st.values():
            if v.get("account_id") in load:
                load[v["account_id"]] += 1
        for lead in LeadStore(cdir).load():
            email = contact_key(lead)
            if not email:
                continue
            row = st.get(email)
            if row and not (row.get("stage") == "queued" and row.get("account_id") not in load):
                continue
            if not gate.allows(lead):
                continue
            if email_on:
                if lead.status != "uploaded" or not active:
                    continue
                due = (_at(lead.updated_at) or t) + timedelta(days=float(li.get("invite_after_days", 1)))
            elif lead.status in ("researched", "uploaded"):
                due = t
            else:
                continue
            if not public_identifier(lead.linkedin_url):
                st[email] = {"stage": "skipped", "stop_reason": "no LinkedIn profile", "account_id": "",
                             "queued_at": _iso(t)}
                continue
            if not load:
                self._wait(f"{name}: an enabled LinkedIn account for this campaign")
                return
            acc_id = min(load, key=lambda k: (load[k], k))       # spread evenly; the lead stays on it
            load[acc_id] += 1
            st[email] = {**(row or {}), "stage": "queued", "account_id": acc_id, "provider_id": "", "chat_id": "",
                         "queued_at": (row or {}).get("queued_at") or _iso(t), "invite_due_at": _iso(due)}

    # ----- 2. stops from other channels ---------------------------------------------
    def _replied_anywhere(self) -> set[str]:
        if getattr(self, "_replied", None) is None:
            out = set()
            for path in (self.dir / "campaigns").glob("*/replies.jsonl"):
                for line in jsonl_lines(path.read_text()):
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    cat = str(r.get("category") or "")
                    if cat in NOT_A_REPLY or cat.startswith("follow_up") or r.get("status") == "followup":
                        continue
                    out.add(str(r.get("lead_email") or r.get("from") or "").lower())
            for path in (self.dir / "campaigns").glob("*/replies_held.json"):   # read while out of AI credit
                try:
                    held = json.loads(path.read_text())
                except ValueError:
                    continue
                for r in held.values() if isinstance(held, dict) else []:
                    if isinstance(r, dict):
                        out.add(str(r.get("lead_email") or r.get("from") or "").lower())
            self._replied = out
        return self._replied

    def _suppressed(self) -> set[str]:
        path = self.dir / "suppression.txt"
        return set(path.read_text().lower().split()) if path.exists() else set()

    def _sync_stops(self, name: str) -> None:
        """Any reply on any channel stops LinkedIn for that lead; an unsubscribe stops everything."""
        st, replied, blocked = self._state(name), self._replied_anywhere(), self._suppressed()
        for email, row in st.items():
            if row.get("stage") in DONE:
                continue
            if email in blocked or email.split("@")[-1] in blocked:
                self._stop(row, "unsubscribed or not interested")
            elif email in replied:
                self._stop(row, "replied")

    def _stop(self, row: dict, reason: str) -> None:
        row.update(stage="stopped", stop_reason=reason, stopped_at=_iso(self.now()))

    # ----- 3. replies -------------------------------------------------------------------
    def _poll(self, acc: dict) -> None:
        """New messages in chats with our leads: replies go to the Reply Handler; a message the owner
        typed by hand stops the lead."""
        by_chat, by_pid = {}, {}
        for name in self.states:
            for email, row in self.states[name].items():
                if row.get("account_id") != acc["account_id"] or not (row.get("provider_id") or row.get("chat_id")):
                    continue
                if row.get("stage") not in TALKING and row.get("stop_reason") != "owner_wrote":
                    continue
                if row.get("chat_id"):
                    by_chat[row["chat_id"]] = (name, email)
                if row.get("provider_id"):
                    by_pid[row["provider_id"]] = (name, email)
        t = self.now()
        e = self.book.entry(acc, t)
        if not by_chat and not by_pid:
            e["last_poll_at"] = _iso(t)
            return
        last = _at(e.get("last_poll_at"))
        since = _iso(last - timedelta(minutes=15) if last else t - timedelta(days=FIRST_POLL_DAYS))
        try:
            chats = [c for c in self.client.chats(acc["account_id"])     # most recent message first
                     if (_at(c.get("last_message_timestamp") or c.get("updated_at")) or t) > _at(since)]
        except (PushBack, Disconnected, Throttled) as exc:
            return self._account_error(acc, exc)
        except UnipileError as exc:
            self.ap.report.errors.append(f"LinkedIn replies for {acc['name']}: {exc}"[:300])
            return
        targets = {}
        for c in chats:
            cid = str(c.get("id") or c.get("chat_id") or "")
            hit = by_chat.get(cid) or by_pid.get(Unipile.chat_user(c))
            if cid and hit:
                targets[cid] = hit
        for name in self.states:                       # chats found while sending, not yet read
            for email, row in self.states[name].items():
                if row.get("chat_id") and row.get("account_id") == acc["account_id"] and \
                        (row.get("check_chat") or ("seen_ids" not in row and row.get("chat_id") in by_chat)):
                    targets[row["chat_id"]] = (name, email)
        new: dict[str, list[dict]] = {}
        for cid, (name, email) in targets.items():
            try:
                msgs = self.client.messages(acc["account_id"], cid)
            except Throttled as exc:
                return self._account_error(acc, exc)
            except UnipileError as exc:
                log.warning("Could not read LinkedIn chat %s: %s", cid, exc)
                continue
            item = self._read_chat(name, email, cid, acc, msgs)
            if item:
                new.setdefault(name, []).append(item)
        for name, items in new.items():
            try:
                self._handle(name, items)
            except Exception as exc:
                from gtm.llm import is_out_of_credit
                if not is_out_of_credit(exc) or not hasattr(self.ap, "_out_of_credit"):
                    raise
                # Out of AI credit: the lead stays stopped as "replied", and the chat is read again next run.
                self.ap._out_of_credit("linkedin replies")
                for i in items:
                    self.states[name][i["email"]]["check_chat"] = True
                self.ap._ai_wait(name, f"answering {len(items)} LinkedIn repl{'y' if len(items) == 1 else 'ies'}")
                continue
            for i in items:                            # read for good only once the reply is logged
                self.states[name][i["email"]]["seen_ids"] = i.pop("seen")
        e["last_poll_at"] = _iso(t)

    def _read_chat(self, name: str, email: str, cid: str, acc: dict, msgs: list[dict]) -> dict | None:
        row = self.states[name][email]
        row["chat_id"] = row.get("chat_id") or cid
        row.pop("check_chat", None)
        seen = list(row.get("seen_ids") or [])
        ours_ids, ours_text = set(row.get("sent_ids") or []), {_norm(x) for x in row.get("sent_texts") or []}
        inbound = []
        for m in sorted(msgs, key=lambda m: str(m.get("timestamp") or "")):
            mid = str(m.get("id") or m.get("message_id") or "")
            if not mid or mid in seen:
                continue
            seen.append(mid)
            if _mine(m):
                if mid in ours_ids or _norm(m.get("text") or "") in ours_text:
                    continue
                if row.get("stage") not in ("replied", "stopped", "skipped"):
                    self._stop(row, "owner_wrote")
                    self.ap.report.actions.append(f"{name}: stopped LinkedIn for {email}: "
                                                  f"{acc['name']} wrote to them by hand")
                else:
                    row["handled_by_person"] = True
            elif (m.get("text") or "").strip():
                inbound.append(m)
        if not inbound:
            row["seen_ids"] = seen[-200:]
            return None
        last = inbound[-1]
        return {"seen": seen[-200:], "id": f"li:{last.get('id') or last.get('message_id')}", "email": email, "chat_id": row["chat_id"],
                "account_id": acc["account_id"], "text": "\n\n".join(m["text"].strip() for m in inbound)[:4000],
                "owner": row.get("stop_reason") == "owner_wrote" or bool(row.get("handled_by_person")),
                "sent_at": str(last.get("timestamp") or "")}

    def _calendar(self, brain):
        if self._cal is None:
            self._cal = self.ap._booking_state(brain)
        return self._cal

    def _handle(self, name: str, items: list[dict]) -> None:
        """LinkedIn replies through the Reply Handler, like email replies."""
        from gtm.agents.replies import handle_replies
        from gtm.knowledge import Knowledge
        from gtm.schemas import BusinessBrain
        from gtm.sending import zone_for
        ap = self.ap
        path = self._cdir(name) / "replies.jsonl"
        seen = {json.loads(x).get("reply_id") for x in jsonl_lines(path.read_text())} if path.exists() else set()
        items = [i for i in items if i["id"] not in seen]
        for i in items:
            row = self.states[name][i["email"]]
            if row.get("stage") != "stopped":
                row.update(stage="replied", replied_at=row.get("replied_at") or _iso(self.now()))
            self.counts["replies"] += 1
        if not items:
            return
        rows = []
        if getattr(ap, "no_ai", "") and ap.cfg.reply_mode != "off":
            from gtm.llm import OutOfCredit
            raise OutOfCredit()                         # read again once there is credit (see _poll)
        if ap.cfg.reply_mode == "off":                 # the Reply Handler is off: log, stop, nothing else
            rows = [{"reply_id": i["id"], "at": _iso(self.now()), "from": i["email"], "lead_email": i["email"],
                     "category": "unclassified", "summary": "", "answer": "", "needs_human": True,
                     "status": "logged", "original": i["text"][:2000], "subject": "LinkedIn message",
                     "channel": "linkedin", "chat_id": i["chat_id"], "account_id": i["account_id"]} for i in items]
        else:
            brain = self.store.load("brain", BusinessBrain)
            cal, kb = self._calendar(brain), Knowledge(self.dir)
            leads = self._leads(name)
            told = ap.pipe._instructions(name)
            for k in range(0, len(items), 15):
                ap._check_budget(limits=False)
                batch, shown, prompt_items = items[k:k + 15], {}, []
                for i in batch:
                    lead = leads.get(i["email"])
                    context, slots = ap._calendar_for(cal, i["email"], zone_for(lead.location) if lead else None)
                    shown[i["id"]] = slots
                    item = {"reply_id": i["id"], "from": i["email"], "subject": "LinkedIn message",
                            "text": i["text"], "calendar": context, "channel": "linkedin"}
                    if kb:
                        item["knowledge"] = kb.search(i["text"])
                    if told:
                        item["customer_instructions"] = told
                    prompt_items.append(item)
                decisions = {d.reply_id: d for d in
                             handle_replies(ap.pipe.llm, ap.pipe.settings, brain, prompt_items,
                                            company=ap.pipe.company_knowledge()).decisions}
                for i in batch:
                    d = decisions.get(i["id"])
                    if d is None:
                        continue
                    r = {"id": i["id"], "from": i["email"], "lead_email": i["email"], "subject": "", "eaccount": "",
                         "thread_id": i["chat_id"], "text": i["text"], "channel": "linkedin"}
                    note = ap._book_or_offer(name, cal, r, d, shown.get(i["id"], {}), brain)
                    row = self._act(name, i, r, d, leads)
                    if note:
                        row["booking"] = note
                    if d.unanswered_question.strip():
                        row["unanswered_question"] = d.unanswered_question.strip()
                        if kb.log_unanswered(d.unanswered_question, i["email"], name):
                            self._wait(f"the client to answer in knowledge/unanswered.md: {d.unanswered_question.strip()}")
                    rows.append(row)
        with path.open("a") as f:
            for row in rows:
                f.write(json.dumps(row) + "\n")
        self._replied = None

    def _act(self, name: str, i: dict, r: dict, d, leads: dict) -> dict:
        from gtm.autopilot import ANSWERED, STOP
        ap, email = self.ap, i["email"]
        if i.get("owner"):
            d.needs_human = True                       # the owner is in this conversation: never answer for them
        row = {"reply_id": i["id"], "at": _iso(self.now()), "from": email, "lead_email": email, "category": d.category,
               "summary": d.summary, "answer": d.answer, "needs_human": d.needs_human,
               "follow_up_days": d.follow_up_days, "referred_contact": d.referred_contact, "status": "logged",
               "original": i["text"][:2000], "subject": "LinkedIn message", "channel": "linkedin",
               "chat_id": i["chat_id"], "account_id": i["account_id"], "eaccount": ""}
        self._stop_email(name, email, d.category)
        if d.category in STOP:
            ap._suppress(email)
            row["status"] = "suppressed"
        if d.category in ANSWERED and d.answer.strip():
            from gtm.agentspec import may_answer
            if may_answer(ap, name) and not d.needs_human:
                row["status"] = "queued"               # sent below, inside the account's working hours
            else:
                row["status"] = "draft"
                self._wait(f"a person to send {'flagged ' if d.needs_human else ''}LinkedIn reply drafts in {name}")
        if d.category == "interested":
            ap.report.actions.append(f"{name}: positive LinkedIn reply from {email}")
        try:
            ap._after_reply(name, r, d, email, leads)
        except Exception as exc:  # noqa: BLE001 - the pipeline must not lose the reply itself
            log.warning("Pipeline update for %s failed: %s", email, exc)
        ap._emit("reply.handled", name, category=d.category, status=row["status"], needs_human=d.needs_human,
                 channel="linkedin")
        return row

    def _stop_email(self, name: str, email: str, category: str) -> None:
        """A LinkedIn reply ends the lead's emails: lead status in the sender, then the sender's blocklist
        (Instantly and the native sender have no softer 'stop this lead' call)."""
        from gtm.operator import LaunchRecord
        st = self.states[name].get(email) or {}
        rec = LaunchRecord(self._cdir(name)).load()
        sender = self.ap._sender()
        if st.get("email_stopped") or sender is None or not rec.get("campaign_id"):
            return
        try:
            if hasattr(sender, "stop_lead"):
                sender.stop_lead(rec["campaign_id"], email)
            else:
                sender.set_interest(rec["campaign_id"], email, category)
                sender.block(email)
            st["email_stopped"] = True
        except Exception as exc:  # noqa: BLE001 - the suppression file and the reply row still protect them
            log.warning("Could not stop emails to %s: %s", email, exc)

    def _send_answers(self) -> None:
        """Answers waiting to go out on LinkedIn: queued here in send mode, and (without gtm/approvals.py)
        drafts approved in the app. A paused agent's queued answers become drafts for a person."""
        from gtm.agentspec import paused as paused_agent
        t = self.now()
        usable = {a["account_id"]: a for a in self._usable()}
        for name in self.ap.campaigns():
            path = self._cdir(name) / "replies.jsonl"
            if not path.exists():
                continue
            lines, changed = jsonl_lines(path.read_text()), False
            out = []
            for line in lines:
                try:
                    row = json.loads(line)
                except ValueError:
                    out.append(line)
                    continue
                if row.get("channel") == "linkedin" and row.get("status") == "queued" and paused_agent(self._cdir(name)):
                    row.update(status="draft", note="the agent was paused before this answer went out")
                    changed = True
                elif row.get("channel") == "linkedin" and row.get("status") in SENT_HERE \
                        and row.get("chat_id"):
                    acc = usable.get(row.get("account_id"))
                    text = (row.get("approved_text") or row.get("answer") or "").strip()
                    if acc and text and self.book.left(acc, "message", t) > 0:
                        try:
                            sent = self.client.send_message(acc["account_id"], row["chat_id"], text)
                        except (PushBack, Disconnected, Throttled) as exc:
                            self._account_error(acc, exc)
                            usable.pop(acc["account_id"], None)
                        except UnipileError as exc:
                            self.ap.report.errors.append(f"LinkedIn answer in {name}: {exc}"[:300])
                        else:
                            self.book.record(acc, "message", t)
                            row.update(status="answered", answered_at=_iso(t), message_id=sent.get("message_id", ""))
                            lead = self._state(name).get(row.get("lead_email") or row.get("from") or "")
                            if lead is not None:
                                lead.setdefault("sent_ids", []).append(sent.get("message_id", ""))
                                lead.setdefault("sent_texts", []).append(text)
                            self.counts["answers"] += 1
                            changed = True
                    elif row["status"] == "queued":
                        self._wait(f"working hours of the LinkedIn account to send answers in {name}")
                out.append(json.dumps(row) if isinstance(row, dict) else line)
            if changed:
                tmp = path.with_suffix(".tmp")
                tmp.write_text("".join(x + "\n" for x in out))
                os.replace(tmp, path)

    # ----- 4. outreach ------------------------------------------------------------------
    def _may_send(self, name: str) -> bool:
        """The agents may reach out for this campaign: autopilot on, sending started (or, LinkedIn alone,
        the Operator on auto or told to go ahead), and approved LinkedIn copy."""
        from gtm.operator import LaunchRecord
        ap, cdir = self.ap, self._cdir(name)
        if not ap.cfg.enabled:
            return False
        from gtm import agentspec
        if agentspec.paused(cdir):
            self._wait(f"{name}: {agentspec.PAUSED_WAIT}")
            return False
        if email_enabled(cdir):
            if LaunchRecord(cdir).load().get("status") != "active":
                return False
        elif ap.mode("operator") != "auto" and "operator" not in ap._campaign(name).go:
            self._wait(f"{name}: a person to tell @Operator to start LinkedIn in the chat")
            return False
        return self._copy(name) is not None

    def _copy(self, name: str) -> dict | None:
        """Approved LinkedIn copy. Missing: the Copywriter writes it. With the Reviewer on auto, copy
        that passes the code checks is approved like the emails (only once the emails are approved)."""
        from gtm.checks import check_linkedin
        from gtm.schemas import BusinessBrain, Sequence
        ap, cdir = self.ap, self._cdir(name)
        copy = load_copy(cdir)
        if not copy:
            if not self.store.versions("sequence", name):
                return None
            if ap.mode("copywriter") == "manual" and "copywriter" not in ap._campaign(name).go:
                self._wait(f"{name}: a person to tell @Copywriter to write the LinkedIn messages")
                return None
            ap._check_budget()
            ap.pipe.write_linkedin_copy(name)
            ap.report.actions.append(f"{name}: LinkedIn messages written")
            copy = load_copy(cdir)
        if copy.get("approved"):
            return copy
        from gtm.sequence import copy_model
        model = copy_model(copy)
        seq = self.store.load("sequence", Sequence, campaign=name) if self.store.versions("sequence", name) else None
        blocking = [i for i in check_linkedin(model, brain=self.store.load("brain", BusinessBrain), seq=seq)
                    if i.severity == "block"]
        if ap.cfg.auto_approve and self.store.is_approved("sequence", name) and not blocking \
                and not edited_by_person(copy):
            copy.update(approved=True, approved_by="autopilot", approved_at=now())
            _save(cdir / "linkedin_copy.json", copy)
            ap.report.actions.append(f"{name}: autopilot approved the LinkedIn messages")
            return copy
        why = f" ({blocking[0].detail})" if blocking else (" (edited in the app)" if edited_by_person(copy) else "")
        self._wait(f"{name}: a person to approve the LinkedIn messages{why}")
        return None

    def _due(self, name: str, li: dict, copy: dict, t: datetime) -> list[tuple]:
        out = []
        for email, row in self._state(name).items():
            stage = row.get("stage")
            if stage == "queued" and (_at(row.get("invite_due_at")) or t) <= t:
                out.append((1, row.get("invite_due_at", ""), name, email, "invite"))
            elif stage == "accepted":
                wait = 0 if row.get("first_degree") else float(li.get("message_after_accept_days", 1))
                if (_at(row.get("accepted_at")) or t) + timedelta(days=wait) <= t:
                    out.append((0, row.get("accepted_at", ""), name, email, "message_1"))
            elif stage == "messaged" and (copy.get("message_2") or "").strip():
                if (_at(row.get("messaged_at")) or t) + timedelta(days=float(li.get("followup_after_days", 4))) <= t:
                    out.append((0, row.get("messaged_at", ""), name, email, "message_2"))
        return out

    def _accepted(self, acc: dict) -> None:
        """Invitations accepted since the last run (the account's newest connections)."""
        t = self.now()
        waiting = [(n, e, r) for n in self.states for e, r in self.states[n].items()
                   if r.get("stage") == "invited" and r.get("account_id") == acc["account_id"]]
        if not waiting:
            return
        try:
            ids = Unipile.relation_ids(self.client.relations(acc["account_id"]))
        except (PushBack, Disconnected, Throttled) as exc:
            return self._account_error(acc, exc)
        except UnipileError as exc:
            log.warning("Could not read connections of %s: %s", acc["name"], exc)
            return
        for name, email, row in waiting:
            if ids & {row.get("provider_id"), row.get("member_id"), row.get("public_id")} - {None, ""}:
                row.update(stage="accepted", accepted_at=_iso(t))
                self.counts["accepted"] += 1
            elif (_at(row.get("invited_at")) or t) + timedelta(days=INVITE_EXPIRE_DAYS) <= t:
                self._stop(row, "invitation not accepted")

    def _share(self, left: int, acc: dict, t: datetime) -> int:
        """This run's part of what is left today, with a little randomness so runs do not look alike."""
        if left <= 0:
            return 0
        share = math.ceil(left / hours_left(acc, t))
        if share > 1 and self.rng.random() < 0.25:
            share -= 1
        return min(left, share)

    def _outreach(self, enabled: list[str]) -> None:
        t = self.now()
        ready = {}
        for name in enabled:
            if self._may_send(name):
                ready[name] = (channels(self._cdir(name))["linkedin"], self._copy(name))
        for acc in self._usable():
            self._accepted(acc)
        if not ready:
            return
        from gtm.agentspec import DailyLeft
        caps = DailyLeft(self.dir, t)              # an agent's own daily limits, under the account's caps
        plan: dict[str, list] = {}
        budget: dict[str, dict] = {}
        for acc in self._usable():
            acts = sorted(a for name, (li, copy) in ready.items() for a in self._due(name, li, copy, t)
                          if self._state(name)[a[3]].get("account_id") == acc["account_id"])
            if acts:
                plan[acc["account_id"]] = acts
                budget[acc["account_id"]] = {"invite": self._share(self.book.left(acc, "invite", t), acc, t),
                                             "message": self._share(self.book.left(acc, "message", t), acc, t)}
        first = True
        while plan:
            if not first:
                gap = self.rng.uniform(*GAP_SECONDS)
                if self.slept + gap > MAX_SLEEP_PER_RUN:
                    break
                self.sleep(gap)
                self.slept += gap
            first = False
            for acc_id in list(plan):
                acc = self.accts[acc_id]
                acts, left = plan[acc_id], budget[acc_id]
                def _kind(a):
                    return "invite" if a[4] == "invite" else "message"
                while acts and (left[_kind(acts[0])] <= 0 or not caps.allows(acts[0][2], _kind(acts[0]))):
                    acts.pop(0)
                if not acts or self.book.entry(acc, self.now())["status"] != "ok" or not in_hours(acc, self.now()):
                    plan.pop(acc_id)
                    continue
                _, _, name, email, kind = acts.pop(0)
                li, copy = ready[name]
                spent = self._do(acc, name, email, kind, li, copy)
                if spent:
                    left[spent] -= 1
                    caps.spend(name, spent)
                if kind == "invite" and self._state(name)[email].get("stage") == "accepted":
                    acts.insert(0, (0, "", name, email, "message_1"))     # already connected: message now
                if self.book.entry(acc, self.now())["status"] != "ok":
                    plan.pop(acc_id)

    def _do(self, acc: dict, name: str, email: str, kind: str, li: dict, copy: dict) -> str:
        """One invitation or message. Returns what it used ('invite', 'message' or '')."""
        row = self._state(name)[email]
        lead = self._leads(name).get(email)
        if lead is None:
            self._stop(row, "lead no longer in the list")
            return ""
        try:
            used = self._invite(acc, name, row, lead, li, copy) if kind == "invite" else \
                self._message(acc, name, row, lead, copy, kind)
        except (PushBack, Disconnected, Throttled) as exc:
            self._account_error(acc, exc)
            return ""
        except UnipileError as exc:
            row["last_error"] = str(exc)[:200]
            self.ap.report.errors.append(f"LinkedIn {kind} for {email} in {name}: {exc}"[:300])
            return ""
        self._save_state(name)
        self.book.save()
        return used

    def _sender_first(self, acc: dict) -> str:
        return (acc["name"].split() or [""])[0]

    def _text(self, template: str, acc: dict, lead: Lead, name: str) -> str:
        from gtm.schemas import BusinessBrain, Sequence
        if name not in self._text_cache:
            fallbacks = {}
            if self.store.versions("sequence", name):
                seq = self.store.load("sequence", Sequence, campaign=name)
                fallbacks = {v.name: v.fallback for v in seq.personalization_variables}
            company = (self.store.read_brief(name) or {}).get("sender_company") or \
                self.store.load("brain", BusinessBrain).company_name
            self._text_cache[name] = (fallbacks, company)
        fallbacks, company = self._text_cache[name]
        return render(template, lead, self._sender_first(acc), fallbacks, company)

    def _invite(self, acc: dict, name: str, row: dict, lead: Lead, li: dict, copy: dict) -> str:
        t = self.now()
        pid = public_identifier(lead.linkedin_url)
        try:
            profile = self.client.profile(acc["account_id"], pid)
        except NotFound:
            row.update(stage="skipped", stop_reason="LinkedIn profile not found")
            return ""
        m = Unipile.member(profile)
        remember_images(self._cdir(name), lead, Unipile.photo(profile), Unipile.company_logo(profile))
        row.update(provider_id=m["id"], member_id=m["member_id"], public_id=m["public_identifier"] or pid)
        if not row["provider_id"]:
            row.update(stage="skipped", stop_reason="LinkedIn profile not found")
            return ""
        if m["network_distance"] == "FIRST_DEGREE":
            from gtm.agentspec import setting
            if setting(self._cdir(name), "skip_connections"):   # an agent told to leave connections alone
                self._stop(row, "already a connection")
                return ""
            row.update(stage="accepted", accepted_at=_iso(t), first_degree=True)   # message at once, no invite
            return ""
        if m["pending"]:
            row.update(stage="invited", invited_at=_iso(t))                       # already invited
            return ""
        note = ""
        if li.get("invite_note", True) and (copy.get("invite_note") or "").strip():
            note = trim_note(self._text(copy["invite_note"], acc, lead, name))
        try:
            self.client.invite(acc["account_id"], row["provider_id"], note)
        except CannotInviteYet:
            row.update(stage="skipped", stop_reason="LinkedIn: they handled an invitation from this account in "
                                                    "the past 3 weeks")
            return ""
        row.update(stage="invited", invited_at=_iso(t))
        if note:
            row.setdefault("sent_texts", []).append(note)
        self.book.record(acc, "invite", t)
        self.counts["invites"] += 1
        return "invite"

    def _message(self, acc: dict, name: str, row: dict, lead: Lead, copy: dict, kind: str) -> str:
        t = self.now()
        text = self._text(copy.get(kind) or "", acc, lead, name)
        if not text:
            return ""
        if kind == "message_1" and not row.get("chat_id"):
            found = [c for c in self.client.chat_with(acc["account_id"], row["provider_id"]) if c.get("chat_id")]
            if found:                                  # a chat exists: read it before writing
                row.update(chat_id=str(found[0]["chat_id"]), check_chat=True)
                msgs = self.client.messages(acc["account_id"], row["chat_id"])
                ours = {_norm(x) for x in row.get("sent_texts") or []}
                if any(_mine(m) and _norm(m.get("text") or "") not in ours for m in msgs):
                    self._stop(row, "owner_wrote")
                    self.ap.report.actions.append(f"{name}: stopped LinkedIn for {lead.email}: "
                                                  f"{acc['name']} already writes to them")
                    return ""
                if any(not _mine(m) and (m.get("text") or "").strip() for m in msgs):
                    return ""                          # they wrote first: the reply step reads it
        if row.get("chat_id"):
            sent = self.client.send_message(acc["account_id"], row["chat_id"], text)
        else:
            sent = self.client.start_chat(acc["account_id"], row["provider_id"], text)
            row["chat_id"] = sent.get("chat_id", "")
        row.setdefault("sent_ids", []).append(sent.get("message_id", ""))
        row.setdefault("sent_texts", []).append(text)
        if kind == "message_1":
            row.update(stage="messaged", messaged_at=_iso(t))
        else:
            row.update(stage="followed_up", followed_up_at=_iso(t))
        self.book.record(acc, "message", t)
        self.counts["messages"] += 1
        return "message"

    def _account_error(self, acc: dict, exc: Exception) -> None:
        t = self.now()
        if isinstance(exc, Throttled):                 # Unipile's limiter, not LinkedIn: try again next run
            self.throttled.add(acc["account_id"])
            log.info("Unipile rate limit for %s (retry after %ss)", acc["name"], exc.retry_after)
            return
        if isinstance(exc, Disconnected):
            self.book.disconnect(acc, str(exc), t)
            self.ap.report.actions.append(f"LinkedIn account {acc['name']} is disconnected")
        elif isinstance(exc, InviteLimit):
            self.book.pause_invites(acc, str(exc), t)
            self.ap.report.actions.append(f"LinkedIn account {acc['name']}: invitations paused for {PAUSE_HOURS} "
                                          "hours (LinkedIn's invitation limit); messages go on")
            self.ap._emit("linkedin.paused", None, account=acc["name"], reason=str(exc)[:200], invites_only=True)
        else:
            self.book.pause(acc, str(exc), t)
            self.ap.report.actions.append(f"LinkedIn account {acc['name']} paused for {PAUSE_HOURS} hours: "
                                          "LinkedIn pushed back")
            self.ap._emit("linkedin.paused", None, account=acc["name"], reason=str(exc)[:200])
        self.book.save()


def send_in_chat(ap, campaign: str, row: dict, text: str) -> dict:
    """Send `text` into the LinkedIn chat of a reply row (approved drafts, reminders). Raises when it cannot
    go out now: no key, the account is off, resting or disconnected, outside its hours, or over today's cap."""
    try:
        from gtm.approvals import SendLater
    except ImportError:                                   # pragma: no cover - approvals ships with the engine
        SendLater = RuntimeError
    client = getattr(ap, "linkedin_client", None) or Unipile.from_env(ap.store.client)
    if client is None:
        raise SendLater("LinkedIn is not set up yet (the LinkedIn service key is missing)")
    acc = {a["account_id"]: a for a in accounts(ap.store.dir, ap.cfg.booking.host_timezone)}.get(row.get("account_id"))
    if acc is None or not acc["enabled"] or not row.get("chat_id"):
        raise RuntimeError("the LinkedIn account of this conversation is not connected or switched off")
    book, t = AccountBook(ap.store.dir), ap.wallclock()
    e = book.entry(acc, t)
    if e["status"] == "disconnected":
        raise RuntimeError(f"LinkedIn account {acc['name']} needs reconnecting")
    if e["status"] != "ok":
        raise SendLater(f"LinkedIn account {acc['name']} is {e['status']}")
    if not in_hours(acc, t):
        raise SendLater(f"outside the working hours of LinkedIn account {acc['name']}")
    if book.left(acc, "message", t) <= 0:
        raise SendLater(f"LinkedIn account {acc['name']} sent its messages for today")
    try:
        sent = client.send_message(acc["account_id"], row["chat_id"], text)
    except Throttled as exc:
        raise SendLater(f"Unipile asked to slow down: {exc}") from exc
    except (PushBack, Disconnected) as exc:
        (book.disconnect if isinstance(exc, Disconnected) else book.pause)(acc, str(exc), t)
        book.save()
        if isinstance(exc, PushBack):
            raise SendLater(f"LinkedIn account {acc['name']} is paused after LinkedIn pushed back") from exc
        raise
    book.record(acc, "message", t)
    book.save()
    path = ap.store.dir / "campaigns" / campaign / "linkedin_state.json"
    leads = _load(path, {})
    lead = leads.get(str(row.get("lead_email") or row.get("from") or "").lower())
    if lead is not None:                               # ours, so the reply step does not take it for the owner's
        lead.setdefault("sent_ids", []).append(sent.get("message_id", ""))
        lead.setdefault("sent_texts", []).append(text)
        _save(path, leads)
    return sent


try:                                                   # approved drafts are sent by gtm/approvals.py when present
    from gtm.approvals import register_channel_sender
except ImportError:
    register_channel_sender = None
if register_channel_sender is not None:
    register_channel_sender("linkedin", send_in_chat)
# Rows this module sends itself: answers queued in send mode, and approved drafts when approvals.py is absent.
SENT_HERE = ("queued",) if register_channel_sender is not None else ("queued", "approved")


def run_linkedin(ap) -> None:
    """The autopilot's LinkedIn step. Tests inject `ap.linkedin_client` and `ap.linkedin_sleep`."""
    LinkedInRunner(ap, client=getattr(ap, "linkedin_client", None),
                   sleep=getattr(ap, "linkedin_sleep", time.sleep)).run()
