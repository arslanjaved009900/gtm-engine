"""Our own email sender: sends campaigns from the client's mailboxes over SMTP and reads replies,
bounces and auto-replies over IMAP. A drop-in for the Instantly adapter (same methods), so the
Campaign Operator, Guardian and Reply Handler work unchanged.

Turn it on per client with GTM_SENDER=native (or GTM_SENDER_<CLIENT>=native) and the mailboxes in
MAILBOXES_<CLIENT> (or MAILBOXES), a JSON list, kept with the other keys, never in the repo:

    [{"email": "dana@getnorthwind.com", "name": "Dana Reyes", "password": "app-password",
      "smtp_host": "smtp.gmail.com", "smtp_port": 587, "imap_host": "imap.gmail.com", "imap_port": 993,
      "daily_limit": 25, "warmup_score": 92}]

`username` defaults to the email. `warmup_score` comes from the warmup partner; the Guardian's
preflight still refuses inboxes under 85. Sending happens in `tick()`, which the send worker runs
every minute (`gtm send-worker <client>`): one email per inbox per 9-15 minutes, inside the
campaign's window and days, within the campaign's and each inbox's daily limit.

State lives in `<client>/native/`: one JSON file per campaign (settings, every lead's place in the
sequence, the Message-IDs sent), `mailboxes.json` (sends in the last 24 hours, last send, IMAP position) and
`replies.jsonl`.
"""

from __future__ import annotations

import contextlib
import email
import email.policy
import fcntl
import hashlib
import hmac
import os
import html
import imaplib
import json
import logging
import random
import re
import smtplib
import urllib.parse
import uuid
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from email.message import EmailMessage
from email.utils import format_datetime, formataddr, make_msgid, parseaddr
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from gtm.leads import jsonl_lines, now
from gtm.providers.base import CampaignStats, ProviderError, SenderAccount
from gtm.sending import EMAIL_GAP_MIN, RANDOM_WAIT_MAX

log = logging.getLogger(__name__)
UTC = timezone.utc
VAR_RE = re.compile(r"{{\s*([a-zA-Z0-9_]+)\s*}}")
BUILTIN = {"firstName": "first_name", "lastName": "last_name", "companyName": "company_name"}
BOUNCE_FROM = re.compile(r"mailer-daemon|postmaster|mail delivery", re.I)
BOUNCE_SUBJECT = re.compile(r"undeliver|delivery status notification|returned mail|delivery failure|"
                            r"failure notice|mail delivery failed|could not be delivered", re.I)
AUTO_SUBJECT = re.compile(r"out of (the )?office|automatic reply|auto(matic)?[- ]?reply|autoreply|"
                          r"on vacation|away from (the )?office|abwesenheit", re.I)
EMAIL_IN_TEXT = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


@dataclass
class Mailbox:
    email: str
    password: str
    smtp_host: str
    imap_host: str
    name: str = ""
    username: str = ""
    smtp_port: int = 587
    imap_port: int = 993
    daily_limit: int = 25
    warmup_score: int | None = None
    active: bool = True

    @property
    def login(self) -> str:
        return self.username or self.email

    @property
    def first_name(self) -> str:
        return (self.name or "").split(" ")[0]


def mailboxes_from_json(text: str) -> list[Mailbox]:
    fields = set(Mailbox.__dataclass_fields__)
    out = []
    for item in json.loads(text or "[]"):
        item = {k: v for k, v in item.items() if k in fields}
        item["email"] = item["email"].lower()
        out.append(Mailbox(**item))
    return out


# --------------------------------------------------------------------------- transports
class SmtpTransport:
    """Sends one message through the mailbox's own SMTP server (STARTTLS on 587, TLS on 465)."""

    def send(self, box: Mailbox, msg: EmailMessage) -> None:
        if box.smtp_port == 465:
            server: smtplib.SMTP = smtplib.SMTP_SSL(box.smtp_host, box.smtp_port, timeout=60)
        else:
            server = smtplib.SMTP(box.smtp_host, box.smtp_port, timeout=60)
            server.starttls()
        try:
            server.login(box.login, box.password)
            server.send_message(msg)
        finally:
            try:
                server.quit()
            except Exception:  # noqa: BLE001
                pass


class ImapTransport:
    """New messages in the inbox since the last UID seen."""

    def fetch_since(self, box: Mailbox, last_uid: int) -> tuple[list[tuple[int, bytes]], int]:
        conn = imaplib.IMAP4_SSL(box.imap_host, box.imap_port)
        try:
            conn.login(box.login, box.password)
            conn.select("INBOX", readonly=True)
            if last_uid <= 0:                     # first look: start from now, do not import history
                typ, data = conn.uid("search", None, "ALL")
                uids = [int(u) for u in (data[0] or b"").split()]
                return [], max(uids) if uids else 0
            typ, data = conn.uid("search", None, f"UID {last_uid + 1}:*")
            uids = [int(u) for u in (data[0] or b"").split() if int(u) > last_uid]
            out = []
            for uid in uids[:200]:
                typ, msg = conn.uid("fetch", str(uid), "(BODY.PEEK[])")
                if msg and isinstance(msg[0], tuple):
                    out.append((uid, msg[0][1]))
            return out, max([last_uid, *uids])
        finally:
            try:
                conn.logout()
            except Exception:  # noqa: BLE001
                pass


# --------------------------------------------------------------------------- helpers
def html_to_text(body: str) -> str:
    """The Operator's <div>-per-line HTML back to plain text (we send text only)."""
    if "<" not in body:
        return body
    text = re.sub(r"<br\s*/?>", "\n", body, flags=re.I)
    text = re.sub(r"</div>\s*", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    return html.unescape(text).strip("\n")


def render(template: str, lead: dict, box: Mailbox) -> str:
    custom = lead.get("custom_variables") or {}

    def value(m: re.Match) -> str:
        name = m.group(1)
        if name == "sendingAccountFirstName":
            return box.first_name or custom.get("sender_first_name", "")
        if name in BUILTIN:
            return str(lead.get(BUILTIN[name]) or "")
        if name in lead and isinstance(lead[name], str):
            return lead[name]
        return str(custom.get(name, ""))
    return VAR_RE.sub(value, template)


def _hm(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


def in_window(payload: dict, at: datetime) -> bool:
    for sch in (payload.get("campaign_schedule") or {}).get("schedules") or []:
        tz = ZoneInfo(sch.get("timezone") or "UTC")
        local = at.astimezone(tz)
        days = sch.get("days") or {}
        # Instantly's days: "0" = Sunday ... "6" = Saturday.
        if not days.get(str((local.weekday() + 1) % 7)):
            continue
        timing = sch.get("timing") or {}
        if _hm(timing.get("from", "09:00")) <= local.time() < _hm(timing.get("to", "17:00")):
            return True
    return False


def _variant_for(email_addr: str, n: int) -> int:
    return int(hashlib.sha1(email_addr.encode()).hexdigest(), 16) % max(1, n)


def classify_incoming(msg: email.message.Message) -> str:
    """'bounce', 'auto' or 'reply'."""
    sender = msg.get("From", "")
    subject = msg.get("Subject", "")
    ctype = msg.get_content_type()
    if ctype == "multipart/report" or BOUNCE_FROM.search(sender) or BOUNCE_SUBJECT.search(subject):
        return "bounce"
    auto = (msg.get("Auto-Submitted", "no").lower() not in ("", "no")) or msg.get("X-Autoreply") \
        or msg.get("X-Autorespond") or (msg.get("Precedence", "").lower() in ("auto_reply", "bulk", "junk"))
    if auto or AUTO_SUBJECT.search(subject):
        return "auto"
    return "reply"


def body_text(msg: email.message.Message) -> str:
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain" and not part.get_filename():
                try:
                    return part.get_content()
                except Exception:  # noqa: BLE001
                    payload = part.get_payload(decode=True) or b""
                    return payload.decode(errors="replace")
        for part in msg.walk():
            if part.get_content_type() == "text/html":
                return html_to_text(re.sub(r"(?s)<(style|script).*?</\1>", "", part.get_content()))
        return ""
    try:
        content = msg.get_content()
    except Exception:  # noqa: BLE001
        content = (msg.get_payload(decode=True) or b"").decode(errors="replace")
    return html_to_text(content) if msg.get_content_type() == "text/html" else content


def strip_quoted(text: str) -> str:
    """The new part of a reply, without the quoted thread under it."""
    lines = []
    for line in text.splitlines():
        if line.startswith(">") or re.match(r"^On .+ wrote:\s*$", line) or re.match(r"^-{2,}\s*Original Message", line) \
                or re.match(r"^From: .+", line) and lines:
            break
        lines.append(line)
    return "\n".join(lines).strip()


# --------------------------------------------------------------------------- the sender
class NativeSender:
    """Same surface as gtm.providers.instantly.Instantly for sending, replies and stats."""

    def __init__(self, state_dir: Path, mailboxes: list[Mailbox], *, smtp=None, imap=None,
                 clock: Callable[[], datetime] = lambda: datetime.now(UTC), rng: random.Random | None = None,
                 unsubscribe_url: str = ""):
        self.dir = state_dir
        (self.dir / "campaigns").mkdir(parents=True, exist_ok=True)
        self.boxes = {b.email: b for b in mailboxes}
        self.smtp, self.imap = smtp or SmtpTransport(), imap or ImapTransport()
        self.clock, self.rng = clock, rng or random.Random()
        self.unsubscribe_url = unsubscribe_url
        self._lock_depth = 0
        self._lock_file = None

    @contextlib.contextmanager
    def _locked(self):
        """One writer at a time across processes: the send worker and the autopilot both change the
        campaign files. Re-entrant within this object."""
        if self._lock_depth == 0:
            self._lock_file = open(self.dir / ".lock", "w")
            fcntl.flock(self._lock_file, fcntl.LOCK_EX)
        self._lock_depth += 1
        try:
            yield
        finally:
            self._lock_depth -= 1
            if self._lock_depth == 0:
                fcntl.flock(self._lock_file, fcntl.LOCK_UN)
                self._lock_file.close()
                self._lock_file = None

    @staticmethod
    def _write(path: Path, text: str) -> None:
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(text)
        os.replace(tmp, path)

    # ----- state -----------------------------------------------------------
    def _cpath(self, cid: str) -> Path:
        return self.dir / "campaigns" / f"{cid}.json"

    def _load(self, cid: str) -> dict:
        path = self._cpath(cid)
        if not path.exists():
            raise ProviderError(f"No native campaign {cid}")
        return json.loads(path.read_text())

    def _store(self, c: dict) -> None:
        self._write(self._cpath(c["id"]), json.dumps(c, indent=1))

    def _all(self) -> list[dict]:
        return [json.loads(p.read_text()) for p in sorted((self.dir / "campaigns").glob("*.json"))]

    def _boxstate(self) -> dict:
        p = self.dir / "mailboxes.json"
        return json.loads(p.read_text()) if p.exists() else {}

    def _save_boxstate(self, s: dict) -> None:
        self._write(self.dir / "mailboxes.json", json.dumps(s, indent=1))

    def _blocklist(self) -> set[str]:
        p = self.dir / "blocklist.txt"
        return set(p.read_text().split()) if p.exists() else set()

    # ----- Instantly-compatible surface ----------------------------------------
    def list_accounts(self) -> list[SenderAccount]:
        return [SenderAccount(email=b.email, active=b.active, warmup_score=b.warmup_score,
                              daily_limit=b.daily_limit, raw={"provider": "native"}) for b in self.boxes.values()]

    def verify(self, address: str):
        raise ProviderError("The native sender does not verify emails; keep a verifier key (Instantly or Treg).")

    def create_campaign(self, payload: dict) -> str:
        with self._locked():
            cid = f"nat-{uuid.uuid4().hex[:12]}"
            self._store({"id": cid, "payload": payload, "status": "paused", "created_at": now(), "leads": {},
                         "daily_limit": payload.get("daily_limit", 0)})
            return cid

    def add_leads(self, campaign_id: str, leads: list[dict]) -> dict:
        with self._locked():
            c = self._load(campaign_id)
            everywhere = {e for other in self._all() for e in other["leads"]}
            blocked = self._blocklist()
            senders = [e.lower() for e in c["payload"].get("email_list") or [] if e.lower() in self.boxes]
            if not senders:
                raise ProviderError("None of the campaign's inboxes are in this client's mailboxes list.")
            added = skipped = 0
            for lead in leads:
                addr = (lead.get("email") or "").lower()
                domain = addr.split("@")[-1]
                if not addr or addr in everywhere or addr in blocked or domain in blocked:
                    skipped += 1
                    continue
                n_variants = len(c["payload"]["sequences"][0]["steps"][0]["variants"])
                c["leads"][addr] = {"lead": lead, "step": 0, "next_at": self.clock().isoformat(),
                                    "mailbox": senders[(len(c["leads"])) % len(senders)],
                                    "variant": _variant_for(addr, n_variants), "message_ids": [],
                                    "status": "active", "subject": ""}
                everywhere.add(addr)
                added += 1
            self._store(c)
            return {"leads_uploaded": added, "skipped_count": skipped}

    def activate(self, campaign_id: str) -> None:
        with self._locked():
            c = self._load(campaign_id)
            c["status"] = "active"
            self._store(c)

    def pause(self, campaign_id: str) -> None:
        with self._locked():
            c = self._load(campaign_id)
            c["status"] = "paused"
            self._store(c)

    def update_campaign(self, campaign_id: str, fields: dict) -> dict:
        with self._locked():
            c = self._load(campaign_id)
            c["payload"].update(fields)
            if "daily_limit" in fields:
                c["daily_limit"] = fields["daily_limit"]
            self._store(c)
            return {"id": campaign_id, **c["payload"]}

    def set_daily_limit(self, campaign_id: str, daily_limit: int) -> None:
        self.update_campaign(campaign_id, {"daily_limit": daily_limit})

    def campaign_stats(self, campaign_id: str) -> CampaignStats:
        c = self._load(campaign_id)
        leads = c["leads"].values()
        sent = sum(len(entry["message_ids"]) for entry in leads)
        return CampaignStats(sent=sent, bounced=sum(1 for x in leads if x["status"] == "bounced"),
                             complaints=0, unsubscribed=sum(1 for x in leads if x["status"] == "unsubscribed"),
                             replies=sum(1 for x in leads if x["status"] == "replied"), raw={"provider": "native"})

    def step_stats(self, campaign_id: str) -> list[dict]:
        c = self._load(campaign_id)
        rows: dict[tuple[int, int], dict] = {}
        for x in c["leads"].values():
            for i in range(len(x["message_ids"])):
                r = rows.setdefault((i, x["variant"]), {"step": i, "variant": x["variant"], "sent": 0, "replies": 0})
                r["sent"] += 1
            if x["status"] == "replied" and x["message_ids"]:
                rows[(len(x["message_ids"]) - 1, x["variant"])]["replies"] += 1
        return sorted(rows.values(), key=lambda r: (r["step"], r["variant"]))

    def list_replies(self, campaign_id: str, limit: int = 100) -> list[dict]:
        path = self.dir / "replies.jsonl"
        if not path.exists():
            return []
        rows = [json.loads(line) for line in jsonl_lines(path.read_text())]
        return [r for r in rows if r["campaign_id"] == campaign_id][-limit:][::-1]

    def send_reply(self, *, reply_to_id: str, eaccount: str, subject: str, text: str) -> None:
        """Answer an incoming message in its thread. reply_to_id is the stored reply id."""
        box = self.boxes.get(eaccount.lower())
        if box is None:
            raise ProviderError(f"{eaccount} is not one of this client's mailboxes")
        path = self.dir / "replies.jsonl"
        rows = {json.loads(line)["id"]: json.loads(line) for line in jsonl_lines(path.read_text())} \
            if path.exists() else {}
        original = rows.get(reply_to_id)
        if original is None:
            raise ProviderError(f"Unknown reply {reply_to_id}")
        msg = self._message(box, original["from"], subject if subject.lower().startswith("re:")
                            else f"Re: {subject}".strip(), text,
                            in_reply_to=original.get("message_id", ""),
                            references=[*original.get("references", []), original.get("message_id", "")])
        self.smtp.send(box, msg)

    def set_interest(self, campaign_id: str, lead_email: str, category: str) -> None:
        with self._locked():
            c = self._load(campaign_id)
            entry = c["leads"].get(lead_email.lower())
            if entry is not None:
                entry["interest"] = category
                self._store(c)

    def block(self, value: str) -> None:
        with self._locked():
            value = value.lower().strip()
            with (self.dir / "blocklist.txt").open("a") as f:
                f.write(value + "\n")
            for c in self._all():
                changed = False
                for addr, entry in c["leads"].items():
                    if (addr == value or addr.endswith("@" + value)) and entry["status"] == "active":
                        entry["status"], changed = "unsubscribed", True
                if changed:
                    self._store(c)

    # ----- the message ----------------------------------------------------------
    def _message(self, box: Mailbox, to: str, subject: str, text: str, *, in_reply_to: str = "",
                 references: list[str] | None = None) -> EmailMessage:
        msg = EmailMessage(policy=email.policy.SMTP)
        msg["From"] = formataddr((box.name, box.email)) if box.name else box.email
        msg["To"] = to
        msg["Subject"] = subject
        msg["Date"] = format_datetime(self.clock())
        msg["Message-ID"] = make_msgid(domain=box.email.split("@")[1])
        if in_reply_to:
            msg["In-Reply-To"] = in_reply_to
            refs = " ".join(r for r in (references or []) if r)
            if refs:
                msg["References"] = refs
        if self.unsubscribe_url:
            secret = os.environ.get("GTM_UNSUBSCRIBE_SECRET", "")
            token = hmac.new(secret.encode(), f"{box.email}:{to}".encode(), hashlib.sha256).hexdigest()[:32]
            query = urllib.parse.urlencode({"e": to, "t": token})
            sep = "&" if "?" in self.unsubscribe_url else "?"
            msg["List-Unsubscribe"] = f"<{self.unsubscribe_url}{sep}{query}>, " \
                                      f"<mailto:{box.email}?subject=unsubscribe>"
            msg["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
        else:
            msg["List-Unsubscribe"] = f"<mailto:{box.email}?subject=unsubscribe>"
        msg.set_content(text)
        return msg

    # ----- the worker's tick -----------------------------------------------------
    def tick(self) -> dict:
        """Read new mail, then send what is due. Returns counts for the log."""
        out = {"read": 0, "replies": 0, "bounces": 0, "sent": 0, "errors": 0}
        with self._locked():
            self._read(out)
            self._send(out)
        return out

    def _read(self, out: dict) -> None:
        state = self._boxstate()
        campaigns = {c["id"]: c for c in self._all()}
        by_msgid = {mid: (cid, addr) for cid, c in campaigns.items()
                    for addr, entry in c["leads"].items() for mid in entry["message_ids"]}
        by_addr = {addr: cid for cid, c in campaigns.items() for addr in c["leads"]}
        dirty: set[str] = set()
        for box in self.boxes.values():
            s = state.setdefault(box.email, {})
            try:
                messages, last = self.imap.fetch_since(box, int(s.get("imap_uid", 0)))
            except Exception as exc:  # noqa: BLE001 - one inbox failing must not stop the others
                log.warning("IMAP read failed for %s: %s", box.email, exc)
                out["errors"] += 1
                continue
            s["imap_uid"] = last
            for _uid, raw in messages:
                out["read"] += 1
                msg = email.message_from_bytes(raw, policy=email.policy.default)
                kind = classify_incoming(msg)
                refs = (msg.get("In-Reply-To", "") + " " + msg.get("References", "")).split()
                hit = next((by_msgid[r] for r in refs if r in by_msgid), None)
                text = body_text(msg)
                if kind == "bounce":
                    candidates = [a.lower() for a in EMAIL_IN_TEXT.findall(text)
                                  + EMAIL_IN_TEXT.findall(msg.get("X-Failed-Recipients", ""))]
                    target = hit or next(((by_addr[a], a) for a in candidates if a in by_addr), None)
                    if target:
                        cid, addr = target
                        campaigns[cid]["leads"][addr]["status"] = "bounced"
                        dirty.add(cid)
                        out["bounces"] += 1
                    continue
                addr = parseaddr(msg.get("From", ""))[1].lower()
                if hit is None and addr in by_addr:
                    hit = (by_addr[addr], addr)
                if hit is None:
                    continue                                   # not about a campaign
                cid, lead_addr = hit
                entry = campaigns[cid]["leads"][lead_addr]
                if kind == "reply" and entry["status"] == "active":
                    entry["status"] = "replied"               # stop_on_reply
                dirty.add(cid)
                row = {"id": f"nr-{uuid.uuid4().hex[:12]}", "campaign_id": cid, "thread_id": refs[0] if refs else "",
                       "from": addr, "lead_email": lead_addr, "eaccount": box.email,
                       "subject": msg.get("Subject", ""), "text": strip_quoted(text)[:4000],
                       "sent_at": msg.get("Date", ""), "message_id": msg.get("Message-ID", ""),
                       "references": refs, "auto_reply": kind == "auto"}
                with (self.dir / "replies.jsonl").open("a") as f:
                    f.write(json.dumps(row) + "\n")
                out["replies"] += 1
        for cid in dirty:
            self._store(campaigns[cid])
        self._save_boxstate(state)

    def _send(self, out: dict) -> None:
        t = self.clock()
        state = self._boxstate()
        # Daily limits count the last 24 hours, so a window that crosses midnight (in UTC or anywhere)
        # cannot reset an inbox's count half way through a sending day.
        day_ago = t - timedelta(hours=24)
        for s in state.values():
            s["sends"] = [x for x in s.get("sends", []) if datetime.fromisoformat(x[0]) > day_ago]
            for old in ("day", "sent", "by_campaign"):
                s.pop(old, None)
        for c in self._all():
            if c["status"] != "active" or not in_window(c["payload"], t):
                continue
            steps = c["payload"]["sequences"][0]["steps"]
            senders = [e.lower() for e in c["payload"].get("email_list") or [] if e.lower() in self.boxes]
            limit = int(c.get("daily_limit") or 0)
            # Campaign cap split across its inboxes (rounded up); the campaign total is enforced too.
            per_box_cap = -(-limit // max(1, len(senders))) if limit else 0
            sent_today = sum(1 for e in senders for x in state.get(e, {}).get("sends", []) if x[1] == c["id"])
            changed = False
            for addr, entry in sorted(c["leads"].items(), key=lambda kv: kv[1]["next_at"]):
                if entry["status"] != "active" or entry["step"] >= len(steps):
                    continue
                if datetime.fromisoformat(entry["next_at"]) > t:
                    continue
                if limit and sent_today >= limit:
                    break
                box = self.boxes.get(entry["mailbox"])
                if box is None or not box.active:
                    continue
                s = state.setdefault(box.email, {})
                s.setdefault("sends", [])
                cap = min(box.daily_limit, per_box_cap) if per_box_cap else box.daily_limit
                if len(s["sends"]) >= box.daily_limit or \
                        sum(1 for x in s["sends"] if x[1] == c["id"]) >= cap:
                    continue
                if s.get("next_ok_at") and datetime.fromisoformat(s["next_ok_at"]) > t:
                    continue
                step = steps[entry["step"]]
                variants = step["variants"]
                v = variants[min(entry["variant"], len(variants) - 1)]
                lead = entry["lead"]
                body = render(html_to_text(v["body"]), lead, box)
                subject = render(v.get("subject") or "", lead, box)
                threaded = entry["step"] > 0 and entry["message_ids"] and \
                    (not subject or subject == entry["subject"])
                if threaded:
                    subject = "Re: " + entry["subject"]
                msg = self._message(box, addr, subject, body,
                                    in_reply_to=entry["message_ids"][-1] if threaded else "",
                                    references=entry["message_ids"] if threaded else None)
                try:
                    self.smtp.send(box, msg)
                except Exception as exc:  # noqa: BLE001 - leave the lead due; try again next tick
                    log.warning("SMTP send from %s to %s failed: %s", box.email, addr, exc)
                    out["errors"] += 1
                    s["next_ok_at"] = (t + timedelta(minutes=EMAIL_GAP_MIN)).isoformat()
                    continue
                if not entry["subject"]:
                    entry["subject"] = subject
                entry["message_ids"].append(msg["Message-ID"])
                entry["step"] += 1
                delay_days = int(step.get("delay") or 0)
                if entry["step"] < len(steps):
                    entry["next_at"] = (t + timedelta(days=max(1, delay_days))).isoformat()
                else:
                    entry["status"] = "completed"
                s["sends"].append([t.isoformat(), c["id"]])
                sent_today += 1
                gap = EMAIL_GAP_MIN + self.rng.uniform(0, RANDOM_WAIT_MAX)
                s["next_ok_at"] = (t + timedelta(minutes=gap)).isoformat()
                out["sent"] += 1
                changed = True
            if changed:
                self._store(c)
        self._save_boxstate(state)
