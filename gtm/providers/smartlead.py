"""Smartlead (smartlead.ai) adapter: the same surface as gtm.providers.instantly.Instantly, so the Campaign
Operator, Guardian, Reply Handler and Analyst work unchanged when a client sends through Smartlead.

Turn it on per client with GTM_SENDER_<CLIENT>=smartlead and the client's key in SMARTLEAD_API_KEY_<CLIENT>
(or a shared SMARTLEAD_API_KEY). Smartlead's API v1: base https://server.smartlead.ai/api/v1, the key goes in
the `api_key` query parameter (never logged: see _redact_logs).

The engine speaks Instantly's shapes (gtm/operator.py builds an Instantly campaign payload); this adapter
translates them:
  payload.sequences          -> POST /campaigns/{id}/sequences (seq_number, seq_delay_details, seq_variants)
  payload.campaign_schedule  -> POST /campaigns/{id}/schedule (timezone, days_of_the_week, start/end hour)
  payload.email_gap          -> the schedule's min_time_btw_emails
  payload.daily_limit        -> the schedule's max_new_leads_per_day (see the gaps below)
  tracking / stop on reply   -> POST /campaigns/{id}/settings
  payload.email_list         -> POST /campaigns/{id}/email-accounts (Smartlead account ids by email)
  {{firstName}} etc.         -> {{first_name}}, {{last_name}}, {{company_name}}; {{sendingAccountFirstName}}
                                -> {{sender_first_name}} (uploaded with every lead as a custom field)

Where Smartlead has no equivalent the adapter degrades on purpose:
  - verify(): Smartlead does not verify emails. Keep an Instantly key (or Treg) for verification.
  - daily_limit: Instantly's is a total of emails a day; Smartlead caps new leads a day. The adapter sets
    max_new_leads_per_day = daily_limit // number of steps (at least 1), so the steady-state total stays under
    the cap; each mailbox's own daily limit in Smartlead still applies.
  - random_wait_max: no setting; Smartlead spaces emails by min_time_btw_emails only.
  - insert_unsubscribe_header: no setting; update_campaign refuses it (the caller logs it and goes on).
  - complaints: Smartlead reports no spam complaints; campaign_stats().complaints is 0.
  - switched-off versions (v_disabled): kept in place with a 0% share of the split (field names unverified).
  - replies: there is no "list replies" call per campaign; list_replies reads the campaign's statistics for
    leads that replied and their message history. Reply ids are "sl:<campaign>:<lead>:<hash>" so send_reply
    can find the message again without any state on disk.
The REST paths and body fields follow Smartlead's public API reference but could not be checked against the
live API from the build sandbox: run `gtm senders-check <client>` once with a real key before a pilot.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from datetime import datetime, timezone
from html import escape
from typing import Any, Callable

from gtm.leads import Verification
from gtm.providers.base import CampaignStats, ProviderError, SenderAccount
from gtm.providers.http import JsonClient

log = logging.getLogger(__name__)
BASE_URL = "https://server.smartlead.ai/api/v1"
ENDPOINTS = {
    "accounts": "/email-accounts/",
    "campaigns": "/campaigns",
    "create": "/campaigns/create",
    "campaign": "/campaigns/{id}",
    "status": "/campaigns/{id}/status",
    "schedule": "/campaigns/{id}/schedule",
    "settings": "/campaigns/{id}/settings",
    "sequences": "/campaigns/{id}/sequences",
    "campaign_accounts": "/campaigns/{id}/email-accounts",
    "add_leads": "/campaigns/{id}/leads",
    "analytics": "/campaigns/{id}/analytics",
    "statistics": "/campaigns/{id}/statistics",
    "lead_by_email": "/leads/",
    "history": "/campaigns/{id}/leads/{lead}/message-history",
    "reply": "/campaigns/{id}/reply-email-thread",
    "categories": "/leads/fetch-categories",
    "category": "/campaigns/{id}/leads/{lead}/category",
    "pause_lead": "/campaigns/{id}/leads/{lead}/pause",
    "resume_lead": "/campaigns/{id}/leads/{lead}/resume",
    "blocklist": "/leads/add-domain-block-list",
}
LEADS_PER_REQUEST = 100
PAGE = 100
MAX_STAT_PAGES = 200            # 20,000 statistics rows: a very large campaign's whole history
# Our reply categories -> Smartlead's lead category names (GET /leads/fetch-categories).
CATEGORY_NAMES = {"interested": "interested", "not_interested": "not interested",
                  "out_of_office": "out of office", "wrong_person": "wrong person"}
VAR_NAMES = {"firstName": "first_name", "lastName": "last_name", "companyName": "company_name",
             "sendingAccountFirstName": "sender_first_name"}
VAR_RE = re.compile(r"{{\s*([a-zA-Z0-9_]+)\s*}}")
TZ_ALIASES = {"Europe/Isle_of_Man": "Europe/London"}   # Instantly has no Europe/London; Smartlead does
SCHEDULE_KEYS = {"campaign_schedule", "daily_limit", "email_gap", "random_wait_max"}
SETTINGS_KEYS = {"stop_on_reply", "stop_on_auto_reply", "open_tracking", "link_tracking", "text_only"}
IGNORED_KEYS = {"name", "random_wait_max"}            # accepted, nothing to set in Smartlead


# --------------------------------------------------------------------------- the key never reaches a log
_KEY_IN_URL = re.compile(r"(api_key=)[^&\s\"']+")


class _RedactKey(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if record.args:
            record.args = tuple(_KEY_IN_URL.sub(r"\1***", str(a)) if "api_key=" in str(a) else a
                                for a in (record.args if isinstance(record.args, tuple) else (record.args,)))
        if isinstance(record.msg, str) and "api_key=" in record.msg:
            record.msg = _KEY_IN_URL.sub(r"\1***", record.msg)
        return True


def _redact_logs() -> None:
    for name in ("httpx2", "httpx", "httpcore"):
        logger = logging.getLogger(name)
        if not any(isinstance(f, _RedactKey) for f in logger.filters):
            logger.addFilter(_RedactKey())


_redact_logs()


class SmartleadApi(JsonClient):
    """JsonClient with the key in the query string, scrubbed from every error message."""

    def __init__(self, api_key: str, **kw):
        super().__init__(BASE_URL, {"Accept": "application/json"}, vendor="Smartlead", **kw)
        self._key = api_key

    def request(self, method: str, path: str, *, json: Any = None, params: dict | None = None) -> Any:
        try:
            return super().request(method, path, json=json, params={**(params or {}), "api_key": self._key})
        except ProviderError as exc:
            msg = str(exc).replace(self._key, "***") if self._key else str(exc)
            if " -> 401" in msg or " -> 403" in msg:
                msg += " (the Smartlead API key was refused)"
            raise ProviderError(_KEY_IN_URL.sub(r"\1***", msg)) from None


# --------------------------------------------------------------------------- translation helpers
def _int(v: Any) -> int:
    try:
        return int(float(str(v).strip().rstrip("%"))) if v not in (None, "") else 0
    except (TypeError, ValueError):
        return 0


def _score(v: Any) -> int | None:
    """Smartlead's warmup reputation ("100%", 97, "97.5") as an int, or None."""
    if v is None:
        return None
    m = re.search(r"\d+(?:\.\d+)?", str(v))
    return round(float(m.group())) if m else None


def to_smartlead_text(text: str) -> str:
    return VAR_RE.sub(lambda m: "{{" + VAR_NAMES.get(m.group(1), m.group(1)) + "}}", text or "")


def _shares(n_live: int) -> list[int]:
    base, extra = divmod(100, max(1, n_live))
    return [base + (1 if i < extra else 0) for i in range(n_live)]


def sequences_body(sequences: list[dict]) -> dict:
    """Instantly's sequences -> Smartlead's. Instantly's `delay` is the wait AFTER a step; Smartlead's
    delay_in_days is the wait BEFORE it, so step i takes step i-1's delay."""
    steps = (sequences or [{}])[0].get("steps") or []
    out = []
    for i, step in enumerate(steps):
        variants = step.get("variants") or []
        delay = int(steps[i - 1].get("delay") or 0) if i else 0
        row: dict = {"seq_number": i + 1, "seq_delay_details": {"delay_in_days": delay}}
        if len(variants) == 1:
            row.update(subject=to_smartlead_text(variants[0].get("subject") or ""),
                       email_body=to_smartlead_text(variants[0].get("body") or ""))
        else:
            live = [j for j, v in enumerate(variants) if not v.get("v_disabled")]
            shares = dict(zip(live, _shares(len(live))))
            row["seq_variants"] = [{"subject": to_smartlead_text(v.get("subject") or ""),
                                    "email_body": to_smartlead_text(v.get("body") or ""),
                                    "variant_label": chr(65 + j) if j < 26 else f"V{j + 1}",
                                    "variant_distribution_percentage": shares.get(j, 0)}
                                   for j, v in enumerate(variants)]
            if len(live) < len(variants):
                row["variant_distribution_type"] = "MANUAL_PERCENTAGE"
        out.append(row)
    return {"sequences": out}


def _current_schedule(campaign: dict) -> dict:
    """What Smartlead has now, from GET /campaigns/{id} (shape varies: be lenient)."""
    cron = campaign.get("scheduler_cron_value") or {}
    if isinstance(cron, str):
        try:
            cron = json.loads(cron)
        except ValueError:
            cron = {}
    return {"timezone": cron.get("tz") or cron.get("timezone"), "days": cron.get("days"),
            "start": cron.get("startHour") or cron.get("start_hour"),
            "end": cron.get("endHour") or cron.get("end_hour"),
            "gap": campaign.get("min_time_btwn_emails") or campaign.get("min_time_btw_emails"),
            "new_leads": campaign.get("max_leads_per_day") or campaign.get("max_new_leads_per_day")}


def schedule_body(fields: dict, current: dict | None = None, n_steps: int = 1) -> dict:
    """Instantly's campaign_schedule / daily_limit / email_gap -> Smartlead's schedule, keeping what is not
    being changed from `current` (see _current_schedule)."""
    cur = current or {}
    sch = ((fields.get("campaign_schedule") or {}).get("schedules") or [{}])[0]
    tz = sch.get("timezone") or cur.get("timezone") or "America/New_York"
    days = sorted(int(k) for k, on in (sch.get("days") or {}).items() if on) if sch.get("days") else \
        (cur.get("days") or [1, 2, 3, 4, 5])
    timing = sch.get("timing") or {}
    if fields.get("daily_limit") is not None:
        new_leads = max(1, int(fields["daily_limit"]) // max(1, n_steps))
    else:
        new_leads = int(cur.get("new_leads") or 20)
    return {"timezone": TZ_ALIASES.get(tz, tz), "days_of_the_week": days,
            "start_hour": timing.get("from") or cur.get("start") or "09:00",
            "end_hour": timing.get("to") or cur.get("end") or "17:00",
            "min_time_btw_emails": int(fields.get("email_gap") or cur.get("gap") or 10),
            "max_new_leads_per_day": new_leads}


def settings_body(fields: dict) -> dict:
    track = []
    if not fields.get("open_tracking", False):
        track.append("DONT_TRACK_EMAIL_OPEN")
    if not fields.get("link_tracking", False):
        track.append("DONT_TRACK_LINK_CLICK")
    body: dict = {"track_settings": track, "send_as_plain_text": bool(fields.get("text_only", True))}
    if fields.get("stop_on_reply", True):
        body["stop_lead_settings"] = "REPLY_TO_AN_EMAIL"
    return body


def lead_body(lead: dict) -> dict:
    custom = {k: ("" if v is None else str(v)) for k, v in (lead.get("custom_variables") or {}).items()}
    return {k: v for k, v in {
        "email": lead.get("email"), "first_name": lead.get("first_name") or "",
        "last_name": lead.get("last_name") or "", "company_name": lead.get("company_name") or "",
        "website": lead.get("website") or "", "custom_fields": custom}.items() if v is not None}


def _rows(data: Any, *keys: str) -> list:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k in keys:
            if isinstance(data.get(k), list):
                return data[k]
    return []


def _html(text: str) -> str:
    return "".join(f"<p>{escape(line)}</p>" if line else "<br>" for line in text.split("\n"))


def _msg_key(item: dict) -> str:
    raw = str(item.get("message_id") or item.get("stats_id") or "") + "|" + str(item.get("time") or "")
    return hashlib.sha1(raw.encode()).hexdigest()[:12]


def _strip_html(body: str) -> str:
    from gtm.providers.native import html_to_text
    return html_to_text(re.sub(r"(?s)<(style|script).*?</\1>", "", body or ""))


# --------------------------------------------------------------------------- the adapter
class Smartlead:
    def __init__(self, api_key: str, client: JsonClient | None = None, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self.api = client or SmartleadApi(api_key, sleep=sleep)
        self.clock = clock
        self._lead_ids: dict[tuple[str, str], int | None] = {}
        self._categories: dict[str, int] | None = None

    # ----- checks ---------------------------------------------------------------
    def check(self) -> str:
        """One read call that proves the key works (`gtm senders-check`, `gtm check-keys`)."""
        accts = self.list_accounts()
        active = sum(a.active for a in accts)
        return f"key accepted; {len(accts)} sending mailboxes ({active} healthy)"

    def verify(self, email: str) -> Verification:
        raise ProviderError("Smartlead does not verify emails; keep a verifier key (Instantly or Treg).")

    # ----- accounts -------------------------------------------------------------
    def list_accounts(self) -> list[SenderAccount]:
        out: list[SenderAccount] = []
        offset = 0
        while True:
            batch = _rows(self.api.request("GET", ENDPOINTS["accounts"], params={"offset": offset, "limit": PAGE}),
                          "data", "email_accounts", "items")
            for a in batch:
                email = str(a.get("from_email") or a.get("username") or "").lower()
                if not email:
                    continue
                warm = a.get("warmup_details") or {}
                active = not a.get("is_suspended") and a.get("is_smtp_success") is not False \
                    and a.get("is_imap_success") is not False
                limit = a.get("message_per_day")
                out.append(SenderAccount(email=email, active=bool(active),
                                         warmup_score=_score(warm.get("warmup_reputation")),
                                         daily_limit=int(limit) if limit is not None else None,
                                         raw={"provider": "smartlead", "id": a.get("id"),
                                              "warmup_status": warm.get("status"),
                                              "smtp_ok": a.get("is_smtp_success"),
                                              "imap_ok": a.get("is_imap_success")}))
            if len(batch) < PAGE or offset > 100_000:
                return out
            offset += PAGE

    def _account_ids(self, emails: list[str]) -> list[int]:
        wanted = [e.lower() for e in emails]
        by_email = {a.email: a.raw.get("id") for a in self.list_accounts()}
        missing = [e for e in wanted if e not in by_email]
        if missing:
            log.warning("Smartlead has no mailbox for %s", ", ".join(missing))
        ids = [by_email[e] for e in wanted if by_email.get(e) is not None]
        if wanted and not ids:
            raise ProviderError("None of the campaign's inboxes are connected in Smartlead: "
                                + ", ".join(wanted[:5]))
        return ids

    # ----- campaigns ------------------------------------------------------------
    def create_campaign(self, payload: dict) -> str:
        data = self.api.request("POST", ENDPOINTS["create"], json={"name": payload.get("name") or "Campaign"})
        cid = (data or {}).get("id") if isinstance(data, dict) else None
        if not cid:
            raise ProviderError(f"Smartlead created no campaign id: {str(data)[:200]}")
        cid = str(cid)
        try:
            self._apply(cid, payload, n_steps=len(((payload.get("sequences") or [{}])[0]).get("steps") or []) or 1,
                        current={})
        except Exception:
            try:                                   # no half-made campaign left behind
                self.api.request("DELETE", ENDPOINTS["campaign"].format(id=cid))
            except Exception as exc:  # noqa: BLE001
                log.warning("Could not delete the unfinished Smartlead campaign %s: %s", cid, exc)
            raise
        return cid

    def _apply(self, cid: str, fields: dict, *, n_steps: int | None = None, current: dict | None = None) -> dict:
        applied: dict = {}
        if "sequences" in fields:
            self.api.request("POST", ENDPOINTS["sequences"].format(id=cid), json=sequences_body(fields["sequences"]))
            applied["sequences"] = fields["sequences"]
        if SCHEDULE_KEYS & set(fields) - {"random_wait_max"}:
            if n_steps is None:
                n_steps = self._n_steps(cid, fields)
            if current is None:
                current = _current_schedule(self._campaign(cid))
            self.api.request("POST", ENDPOINTS["schedule"].format(id=cid),
                             json=schedule_body(fields, current, n_steps))
            applied.update({k: fields[k] for k in SCHEDULE_KEYS if k in fields})
        if SETTINGS_KEYS & set(fields):
            self.api.request("POST", ENDPOINTS["settings"].format(id=cid), json=settings_body(fields))
            applied.update({k: fields[k] for k in SETTINGS_KEYS if k in fields})
        if fields.get("email_list"):
            self.api.request("POST", ENDPOINTS["campaign_accounts"].format(id=cid),
                             json={"email_account_ids": self._account_ids(fields["email_list"])})
            applied["email_list"] = fields["email_list"]
        return applied

    def _campaign(self, cid: str) -> dict:
        data = self.api.request("GET", ENDPOINTS["campaign"].format(id=cid))
        return data if isinstance(data, dict) else {}

    def _sequences(self, cid: str) -> list[dict]:
        return _rows(self.api.request("GET", ENDPOINTS["sequences"].format(id=cid)), "data", "sequences")

    def _n_steps(self, cid: str, fields: dict) -> int:
        if fields.get("sequences"):
            return len(fields["sequences"][0].get("steps") or []) or 1
        try:
            return len(self._sequences(cid)) or 1
        except ProviderError:
            return 1

    def add_leads(self, campaign_id: str, leads: list[dict]) -> dict:
        totals: dict[str, int] = {}
        for i in range(0, len(leads), LEADS_PER_REQUEST):
            data = self.api.request("POST", ENDPOINTS["add_leads"].format(id=campaign_id), json={
                "lead_list": [lead_body(lead) for lead in leads[i:i + LEADS_PER_REQUEST]],
                "settings": {"ignore_global_block_list": False, "ignore_unsubscribe_list": False,
                             "ignore_duplicate_leads_in_other_campaign": False}})
            for k, v in (data or {}).items() if isinstance(data, dict) else ():
                if isinstance(v, int) and not isinstance(v, bool):
                    totals[k] = totals.get(k, 0) + v
        if "upload_count" in totals:
            totals["leads_uploaded"] = totals["upload_count"]     # Instantly's name, for the event log
        return totals

    def activate(self, campaign_id: str) -> None:
        self.api.request("POST", ENDPOINTS["status"].format(id=campaign_id), json={"status": "START"})

    def pause(self, campaign_id: str) -> None:
        self.api.request("POST", ENDPOINTS["status"].format(id=campaign_id), json={"status": "PAUSED"})

    def update_campaign(self, campaign_id: str, fields: dict) -> dict:
        """Apply what Smartlead has a setting for. Fields with no equivalent are refused when nothing else
        was asked (so the caller can log it), and skipped with a warning otherwise."""
        unknown = set(fields) - SCHEDULE_KEYS - SETTINGS_KEYS - IGNORED_KEYS - {"sequences", "email_list"}
        if unknown and not (set(fields) - unknown - IGNORED_KEYS):
            raise ProviderError(f"Smartlead has no setting for {', '.join(sorted(unknown))}")
        if unknown:
            log.warning("Smartlead has no setting for %s; skipped", ", ".join(sorted(unknown)))
        applied = self._apply(str(campaign_id), fields)
        return {"id": str(campaign_id), **applied}

    def set_daily_limit(self, campaign_id: str, daily_limit: int) -> None:
        self.update_campaign(campaign_id, {"daily_limit": daily_limit})

    def campaign_stats(self, campaign_id: str) -> CampaignStats:
        row = self.api.request("GET", ENDPOINTS["analytics"].format(id=campaign_id)) or {}
        row = row if isinstance(row, dict) else {}
        return CampaignStats(sent=_int(row.get("sent_count")), bounced=_int(row.get("bounce_count")),
                             complaints=0,                     # Smartlead reports no spam complaints
                             unsubscribed=_int(row.get("unsubscribed_count")),
                             replies=_int(row.get("reply_count")), raw=row)

    # ----- per-step results and replies ---------------------------------------------
    def _statistics(self, campaign_id: str, **params) -> list[dict]:
        out: list[dict] = []
        for page in range(MAX_STAT_PAGES):
            data = self.api.request("GET", ENDPOINTS["statistics"].format(id=campaign_id),
                                    params={"offset": page * PAGE, "limit": PAGE, **params})
            batch = _rows(data, "data", "items")
            out += batch
            if len(batch) < PAGE:
                break
        return out

    def step_stats(self, campaign_id: str) -> list[dict]:
        """Sent and replies per step and version (variant 0 = A), from the campaign's statistics."""
        position: dict[str, int] = {}
        try:
            for seq in self._sequences(campaign_id):
                for j, v in enumerate(seq.get("seq_variants") or seq.get("sequence_variants") or []):
                    if v.get("id") is not None:
                        position[str(v["id"])] = j
        except ProviderError as exc:
            log.warning("Smartlead sequences for %s unreadable: %s", campaign_id, exc)
        rows: dict[tuple[int, int], dict] = {}
        for r in self._statistics(campaign_id):
            if "sent_time" in r and not r["sent_time"]:
                continue                               # queued, not sent yet
            step = max(0, _int(r.get("sequence_number") or r.get("email_seq_number") or 1) - 1)
            vid = r.get("seq_variant_id") or r.get("variant_id")
            variant = position.get(str(vid), 0) if vid is not None else 0
            row = rows.setdefault((step, variant), {"step": step, "variant": variant, "sent": 0, "replies": 0})
            row["sent"] += 1
            row["replies"] += bool(r.get("reply_time"))
        return sorted(rows.values(), key=lambda r: (r["step"], r["variant"]))

    def _lead_id(self, campaign_id: str, email: str) -> int | None:
        key = (str(campaign_id), email.lower())
        if key not in self._lead_ids:
            data = self.api.request("GET", ENDPOINTS["lead_by_email"], params={"email": email.lower()})
            lead = data[0] if isinstance(data, list) and data else data if isinstance(data, dict) else {}
            self._lead_ids[key] = lead.get("id") if lead else None
        return self._lead_ids[key]

    def _history(self, campaign_id: str, lead_id: Any) -> list[dict]:
        data = self.api.request("GET", ENDPOINTS["history"].format(id=campaign_id, lead=lead_id))
        return _rows(data, "history", "data")

    def list_replies(self, campaign_id: str, limit: int = 100) -> list[dict]:
        """Received emails (replies) for one campaign, newest first, in Instantly's row shape."""
        replied: dict[str, str] = {}
        for r in self._statistics(campaign_id, email_status="replied"):
            email = str(r.get("lead_email") or "").lower()
            if email and r.get("reply_time"):
                replied[email] = max(replied.get(email, ""), str(r["reply_time"]))
        out: list[dict] = []
        for email in sorted(replied, key=replied.get, reverse=True)[:limit]:
            lead_id = self._lead_id(campaign_id, email)
            if lead_id is None:
                continue
            history = self._history(campaign_id, lead_id)
            ours = next((str(h.get("from") or "") for h in history if str(h.get("type", "")).upper() == "SENT"), "")
            for h in history:
                if str(h.get("type", "")).upper() != "REPLY":
                    continue
                out.append({"id": f"sl:{campaign_id}:{lead_id}:{_msg_key(h)}",
                            "thread_id": str(h.get("message_id") or ""),
                            "from": str(h.get("from") or email).lower(), "lead_email": email,
                            "eaccount": str(h.get("to") or ours).lower(), "subject": str(h.get("subject") or ""),
                            "text": _strip_html(str(h.get("email_body") or ""))[:4000],
                            "sent_at": str(h.get("time") or ""), "channel": "email"})
        out.sort(key=lambda r: r["sent_at"], reverse=True)
        return out[:limit]

    def send_reply(self, *, reply_to_id: str, eaccount: str, subject: str, text: str) -> None:
        """Answer a reply in its thread (Smartlead sends from the mailbox of the thread)."""
        parts = reply_to_id.split(":")
        if len(parts) != 4 or parts[0] != "sl":
            raise ProviderError(f"Not a Smartlead reply id: {reply_to_id}")
        _, cid, lead_id, key = parts
        item = next((h for h in self._history(cid, lead_id)
                     if str(h.get("type", "")).upper() == "REPLY" and _msg_key(h) == key), None)
        if item is None:
            raise ProviderError(f"Smartlead has no message {reply_to_id} any more")
        self.api.request("POST", ENDPOINTS["reply"].format(id=cid), json={
            "email_stats_id": item.get("stats_id"), "email_body": _html(text),
            "reply_message_id": item.get("message_id"), "reply_email_time": item.get("time"),
            "reply_email_body": item.get("email_body") or "", "add_signature": False})

    def set_interest(self, campaign_id: str, lead_email: str, category: str) -> None:
        if category not in CATEGORY_NAMES:
            return
        if self._categories is None:
            data = self.api.request("GET", ENDPOINTS["categories"])
            self._categories = {str(c.get("name") or "").strip().lower(): c.get("id")
                                for c in _rows(data, "data", "categories") if c.get("id") is not None}
        category_id = self._categories.get(CATEGORY_NAMES[category])
        lead_id = self._lead_id(campaign_id, lead_email)
        if category_id is None or lead_id is None:
            return
        self.api.request("POST", ENDPOINTS["category"].format(id=campaign_id, lead=lead_id), json={
            "category_id": category_id, "pause_lead": category in ("not_interested", "wrong_person")})

    def block(self, value: str) -> None:
        """Add an email or domain to the global block list: never contacted again."""
        self.api.request("POST", ENDPOINTS["blocklist"], json={"domain_block_list": [value.lower().strip()]})

    def stop_lead(self, campaign_id: str, lead_email: str) -> None:
        """No more emails to this lead in this campaign (a reply on another channel)."""
        lead_id = self._lead_id(campaign_id, lead_email)
        if lead_id is None:
            raise ProviderError(f"{lead_email} is not in Smartlead campaign {campaign_id}")
        self.api.request("POST", ENDPOINTS["pause_lead"].format(id=campaign_id, lead=lead_id))

    def pause_lead(self, campaign_id: str, lead_email: str, until: datetime) -> bool:
        """Hold a lead's next email until `until` (an out-of-office lead): pause, then resume with a delay."""
        lead_id = self._lead_id(campaign_id, lead_email)
        if lead_id is None:
            return False
        days = max(1, -(-int((until - self.clock()).total_seconds()) // 86400))
        self.api.request("POST", ENDPOINTS["pause_lead"].format(id=campaign_id, lead=lead_id))
        self.api.request("POST", ENDPOINTS["resume_lead"].format(id=campaign_id, lead=lead_id),
                         json={"resume_lead_with_delay_days": days})
        return True
