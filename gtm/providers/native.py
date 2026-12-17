"""Our own email sender: sends campaigns from the client's mailboxes over SMTP and reads replies,
bounces and auto-replies over IMAP. A drop-in for the Instantly adapter (same methods), so the
Campaign Operator, Guardian and Reply Handler work unchanged.

Turn it on per client with GTM_SENDER=native (or GTM_SENDER_<CLIENT>=native) and the mailboxes in
MAILBOXES_<CLIENT> (or MAILBOXES), a JSON list, kept with the other keys, never in the repo:

    [{"email": "dana@getnorthwind.com", "name": "Dana Reyes", "password": "app-password",
      "smtp_host": "smtp.gmail.com", "smtp_port": 587, "imap_host": "imap.gmail.com", "imap_port": 993,
      "daily_limit": 25, "warmup_score": 92}]

`username` defaults to the email. `warmup_score` comes from the warmup partner; the Guardian's
preflight still refuses inboxes under 85.

Google Workspace and Microsoft 365 mailboxes connected with OAuth carry `"auth": "google_oauth"` or
`"auth": "microsoft_oauth"` and a `refresh_token` instead of a password; the server names default to the
provider's (smtp.gmail.com / imap.gmail.com, smtp.office365.com / outlook.office365.com). The engine turns the
refresh token into a short-lived access token with the platform's OAuth app (GOOGLE_CALENDAR_CLIENT_ID/SECRET,
MS_CALENDAR_CLIENT_ID/SECRET/TENANT), keeps it in memory until it expires, and signs in with XOAUTH2. A refused
refresh token counts as a sign-in failure for mailbox health. Mailboxes bought through Layveo Mailboxes
(`"source": "layveo"`, `inboxkit_uid`) are password mailboxes; their warmup score comes from InboxKit
(gtm/inboxkit.py). Sending happens in `tick()`, which the send worker runs
every minute (`gtm send-worker <client>`): one email per inbox per 9-15 minutes, inside the
campaign's window and days, within the campaign's and each inbox's daily limit.

State lives in `<client>/native/`: one JSON file per campaign (settings, every lead's place in the
sequence, the Message-IDs sent), `mailboxes.json` (sends in the last 24 hours, last send, IMAP position,
health) and `replies.jsonl`.

Mailbox health (`status` in mailboxes.json, checked every tick):
  active     sends.
  resting    sends nothing until `rest_until` (72 hours): its own bounce rate reached the Guardian's
             halve threshold, or an inbox placement test (gtm/placement.py) found it in spam. Its leads
             that have not had a first email move to the other active mailboxes.
  suspended  repeated sign-in failures (SMTP or IMAP): the password or app password needs a person. All
             its pending leads move to the other active mailboxes. It is tried again once a day.
New leads go to the active mailbox with the fewest pending leads, so sends stay balanced.
`mailbox_health()` reports when fewer than 2 mailboxes are healthy or spare capacity is under 10%.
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
import threading
import time as _time
import urllib.parse
import uuid
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from email.message import EmailMessage
from email.utils import format_datetime, formataddr, make_msgid, parseaddr
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from gtm.config import Caps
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

REST_HOURS = 72                  # a mailbox with too many bounces, or in spam, rests this long
AUTH_FAILURES_TO_SUSPEND = 3     # sign-in failures in a row before a mailbox is suspended
RETRY_SUSPENDED_HOURS = 24       # a suspended mailbox is tried again once a day (its password may be fixed)
MIN_HEALTHY = 2                  # fewer healthy mailboxes than this: tell a person
MIN_SPARE_SHARE = 0.10           # spare daily capacity under 10%: tell a person
PROVIDER_NOT_SENDING = {"inactive", "suspended", "failed", "renewal_failed", "scheduled_for_cancellation",
                        "cancelled", "archived", "deleted"}     # Layveo Mailboxes (InboxKit) states
# A mailbox with no warmup score yet (Google / Microsoft sign-in, newly bought mailboxes) is not refused: it
# starts at RAMP_START emails a day and adds RAMP_STEP every RAMP_DAYS from its first send, up to its limit.
RAMP_START, RAMP_STEP, RAMP_DAYS = 5, 5, 3
# Every new mailbox, warmed up or not, also ramps from RAMP_START cold emails a day to its own limit over
# RAMP_FULL_DAYS from its first cold send: a sudden jump in volume is what providers flag.
RAMP_FULL_DAYS = 14
# The most cold emails one sending domain sends in 24 hours, across all its mailboxes: one bad day on a domain
# should never be able to burn it (GTM_DOMAIN_DAILY_CAP overrides; 0 switches the cap off).
DOMAIN_DAILY_CAP = 75


def ramp_limit(box: "Mailbox", state: dict, at: datetime) -> int:
    """Today's daily limit for a mailbox: its own limit, ramped up over its first RAMP_FULL_DAYS of sending
    (and more slowly while its warmup score is unknown)."""
    first = state.get("first_send_at")
    days = max(0, (at - datetime.fromisoformat(first)).days) if first else 0
    limit = box.daily_limit
    if days < RAMP_FULL_DAYS and limit > RAMP_START:
        limit = min(limit, RAMP_START + (box.daily_limit - RAMP_START) * days // RAMP_FULL_DAYS)
    if box.warmup_score is None:
        limit = min(limit, RAMP_START + RAMP_STEP * (days // RAMP_DAYS))
    return limit


def domain_of(address: str) -> str:
    return address.rsplit("@", 1)[-1].lower()


# A campaign whose payload has "driven": true is run step by step by an outreach tree (gtm/sequence.py):
# a lead waits (next_at = HELD) until send_step() makes one email due, and waits again after it is sent.
HELD = "9999-12-31T00:00:00+00:00"
AUTH_ERROR = re.compile(r"authenticat|AUTHENTICATIONFAILED|invalid credentials|username and password|"
                        r"login failed|\b535\b|\b534\b", re.I)


OAUTH_PRESETS = {           # auth -> (smtp_host, smtp_port, imap_host, imap_port)
    "google_oauth": ("smtp.gmail.com", 587, "imap.gmail.com", 993),
    "microsoft_oauth": ("smtp.office365.com", 587, "outlook.office365.com", 993),
}
AUTH_KINDS = ("password", *OAUTH_PRESETS)


@dataclass
class Mailbox:
    email: str
    password: str = ""
    smtp_host: str = ""
    imap_host: str = ""
    name: str = ""
    username: str = ""
    smtp_port: int = 587
    imap_port: int = 993
    daily_limit: int = 25
    warmup_score: int | None = None
    active: bool = True
    auth: str = "password"            # "password" | "google_oauth" | "microsoft_oauth"
    refresh_token: str = ""           # OAuth mailboxes only; a secret, never logged
    source: str = ""                  # "manual" | "google" | "microsoft" | "layveo" (bought via InboxKit)
    inboxkit_uid: str = ""

    @property
    def login(self) -> str:
        return self.username or self.email

    @property
    def first_name(self) -> str:
        return (self.name or "").split(" ")[0]

    @property
    def oauth(self) -> bool:
        return self.auth in OAUTH_PRESETS

    def __repr__(self) -> str:                # no password or token in logs or tracebacks
        return f"Mailbox({self.email!r}, auth={self.auth!r})"


def mailboxes_from_json(text: str) -> list[Mailbox]:
    fields = set(Mailbox.__dataclass_fields__)
    out = []
    for item in json.loads(text or "[]"):
        item = {k: v for k, v in item.items() if k in fields and v is not None}
        item["email"] = item["email"].lower()
        auth = str(item.get("auth") or "password").lower()
        if auth not in AUTH_KINDS:
            raise ValueError(f"{item['email']}: unknown auth {auth!r} (password, google_oauth, microsoft_oauth)")
        item["auth"] = auth
        if auth in OAUTH_PRESETS:
            smtp_host, smtp_port, imap_host, imap_port = OAUTH_PRESETS[auth]
            item.setdefault("smtp_host", smtp_host)
            item.setdefault("smtp_port", smtp_port)
            item.setdefault("imap_host", imap_host)
            item.setdefault("imap_port", imap_port)
        out.append(Mailbox(**item))
    return out


# --------------------------------------------------------------------------- OAuth (XOAUTH2)
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
MS_TOKEN_URL = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
MS_MAIL_SCOPE = "offline_access https://outlook.office.com/SMTP.Send https://outlook.office.com/IMAP.AccessAsUser.All"
TOKEN_EARLY_SECONDS = 120        # refresh this long before the access token expires


class OAuthError(Exception):
    """The provider refused the refresh token (revoked, expired, wrong app): a sign-in failure the mailbox's
    owner fixes by connecting the mailbox again. Counts towards suspending the mailbox."""


class OAuthUnavailable(Exception):
    """The token endpoint could not be reached or the OAuth app is not configured: not the mailbox's fault,
    so it never suspends a mailbox."""


def _http_post_form(url: str, data: dict) -> tuple[int, dict]:
    import httpx2 as httpx
    r = httpx.post(url, data=data, timeout=30)
    try:
        body = r.json() if r.content else {}
    except ValueError:
        body = {}
    return r.status_code, body if isinstance(body, dict) else {}


class TokenCache:
    """Access tokens for OAuth mailboxes, refreshed from their refresh tokens and kept in memory (never on
    disk) until shortly before they expire. Thread-safe; one per process is enough (`TOKENS`)."""

    def __init__(self, post: Callable[[str, dict], tuple[int, dict]] | None = None,
                 clock: Callable[[], float] = _time.time, env: dict | None = None):
        self.post = post or _http_post_form
        self.clock = clock
        self.env = env
        self._cache: dict[str, tuple[str, float]] = {}
        self._lock = threading.Lock()

    def _env(self, name: str) -> str:
        return ((self.env if self.env is not None else os.environ).get(name) or "").strip()

    @staticmethod
    def _key(box: Mailbox) -> str:
        return f"{box.auth}:{box.email}:{hashlib.sha256(box.refresh_token.encode()).hexdigest()}"

    def request(self, box: Mailbox) -> tuple[str, dict]:
        """(token URL, form) for this mailbox's provider. Raises OAuthUnavailable when the app is not set."""
        if box.auth == "google_oauth":
            cid, sec = self._env("GOOGLE_CALENDAR_CLIENT_ID"), self._env("GOOGLE_CALENDAR_CLIENT_SECRET")
            if not cid or not sec:
                raise OAuthUnavailable("the Google OAuth app is not set up (GOOGLE_CALENDAR_CLIENT_ID and "
                                       "GOOGLE_CALENDAR_CLIENT_SECRET)")
            return GOOGLE_TOKEN_URL, {"client_id": cid, "client_secret": sec, "grant_type": "refresh_token",
                                      "refresh_token": box.refresh_token}
        cid, sec = self._env("MS_CALENDAR_CLIENT_ID"), self._env("MS_CALENDAR_CLIENT_SECRET")
        if not cid or not sec:
            raise OAuthUnavailable("the Microsoft OAuth app is not set up (MS_CALENDAR_CLIENT_ID and "
                                   "MS_CALENDAR_CLIENT_SECRET)")
        tenant = self._env("MS_CALENDAR_TENANT") or "common"
        return MS_TOKEN_URL.format(tenant=urllib.parse.quote(tenant, safe="")), {
            "client_id": cid, "client_secret": sec, "grant_type": "refresh_token",
            "refresh_token": box.refresh_token, "scope": MS_MAIL_SCOPE}

    def token(self, box: Mailbox) -> str:
        if not box.oauth:
            raise ValueError(f"{box.email} signs in with a password, not OAuth")
        if not box.refresh_token:
            raise OAuthError(f"{box.email}: OAuth sign-in failed: no refresh token saved; connect the mailbox again")
        key = self._key(box)
        with self._lock:
            hit = self._cache.get(key)
            if hit and hit[1] > self.clock():
                return hit[0]
        url, form = self.request(box)
        try:
            status, body = self.post(url, form)
        except Exception as exc:  # noqa: BLE001 - network trouble is not the mailbox's fault
            raise OAuthUnavailable(f"{box.email}: token endpoint unreachable ({type(exc).__name__})") from None
        if status >= 500 or status == 429:
            raise OAuthUnavailable(f"{box.email}: token endpoint answered {status}")
        token = body.get("access_token") if status < 300 else None
        if not token:
            code = str(body.get("error") or status)[:60]
            raise OAuthError(f"{box.email}: OAuth sign-in failed ({code}): connect the mailbox again")
        try:
            ttl = float(body.get("expires_in") or 3600)
        except (TypeError, ValueError):
            ttl = 3600.0
        with self._lock:
            self._cache[key] = (str(token), self.clock() + max(60.0, ttl - TOKEN_EARLY_SECONDS))
        return str(token)

    def forget(self, box: Mailbox) -> None:
        with self._lock:
            self._cache.pop(self._key(box), None)


TOKENS = TokenCache()


def xoauth2(user: str, token: str) -> str:
    """The SASL XOAUTH2 initial response (before base64)."""
    return f"user={user}\x01auth=Bearer {token}\x01\x01"


def smtp_sign_in(server: smtplib.SMTP, box: Mailbox, tokens: TokenCache | None = None) -> None:
    """Password login, or AUTH XOAUTH2 for OAuth mailboxes. Call after STARTTLS."""
    if not box.oauth:
        server.login(box.login, box.password)
        return
    tokens = tokens or TOKENS
    auth = xoauth2(box.login, tokens.token(box))
    server.ehlo_or_helo_if_needed()
    try:
        # A refused token gets a 334 challenge with the error; answering it with an empty line ends the
        # exchange with 535, which smtplib raises as SMTPAuthenticationError.
        server.auth("XOAUTH2", lambda challenge=None: auth if challenge is None else "")
    except smtplib.SMTPAuthenticationError:
        tokens.forget(box)
        raise


def imap_sign_in(conn: imaplib.IMAP4, box: Mailbox, tokens: TokenCache | None = None) -> None:
    """Password login, or AUTHENTICATE XOAUTH2 for OAuth mailboxes."""
    if not box.oauth:
        conn.login(box.login, box.password)
        return
    tokens = tokens or TOKENS
    auth = xoauth2(box.login, tokens.token(box)).encode()
    try:
        conn.authenticate("XOAUTH2", lambda _challenge: auth)
    except imaplib.IMAP4.error:
        tokens.forget(box)
        raise


# --------------------------------------------------------------------------- transports
class SmtpTransport:
    """Sends one message through the mailbox's own SMTP server (STARTTLS on 587, TLS on 465)."""

    def __init__(self, tokens: TokenCache | None = None):
        self.tokens = tokens

    def send(self, box: Mailbox, msg: EmailMessage) -> None:
        if box.smtp_port == 465:
            server: smtplib.SMTP = smtplib.SMTP_SSL(box.smtp_host, box.smtp_port, timeout=60)
        else:
            server = smtplib.SMTP(box.smtp_host, box.smtp_port, timeout=60)
            server.ehlo()
            server.starttls()
            server.ehlo()
        try:
            smtp_sign_in(server, box, self.tokens)
            if msg is not None:
                server.send_message(msg)
        finally:
            try:
                server.quit()
            except Exception:  # noqa: BLE001
                pass

    def check(self, box: Mailbox) -> None:
        """Sign in and out without sending anything (`gtm senders-check`)."""
        self.send(box, None)  # type: ignore[arg-type]


class ImapTransport:
    """New messages in the inbox since the last UID seen."""

    def __init__(self, tokens: TokenCache | None = None):
        self.tokens = tokens

    def fetch_since(self, box: Mailbox, last_uid: int) -> tuple[list[tuple[int, bytes]], int]:
        conn = imaplib.IMAP4_SSL(box.imap_host, box.imap_port)
        try:
            imap_sign_in(conn, box, self.tokens)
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


def imap_check(box: Mailbox, tokens: TokenCache | None = None) -> None:
    """Sign in to the mailbox's IMAP server and out again (`gtm senders-check`)."""
    conn = imaplib.IMAP4_SSL(box.imap_host, box.imap_port)
    try:
        imap_sign_in(conn, box, tokens)
    finally:
        try:
            conn.logout()
        except Exception:  # noqa: BLE001
            pass


SPAM_FOLDERS = ("[Gmail]/Spam", "Junk Email", "Junk", "Spam", "INBOX.Spam", "INBOX.Junk")


class SeedImap:
    """Finds a placement-test email in a seed inbox: 'inbox', 'spam', or None when it has not arrived."""

    def __init__(self, tokens: TokenCache | None = None):
        self.tokens = tokens

    def locate(self, seed: Mailbox, token: str) -> str | None:
        conn = imaplib.IMAP4_SSL(seed.imap_host, seed.imap_port)
        try:
            imap_sign_in(conn, seed, self.tokens)
            for folder, where in (("INBOX", "inbox"), *((f, "spam") for f in SPAM_FOLDERS)):
                typ, _ = conn.select(f'"{folder}"', readonly=True)
                if typ != "OK":
                    continue                      # this provider names its spam folder differently
                typ, data = conn.uid("search", None, "SUBJECT", f'"{token}"')
                if typ == "OK" and (data[0] or b"").split():
                    return where
            return None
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


MONTHS = {m: i + 1 for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct",
                                          "nov", "dec"])}
_MONTH = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
DATE_PATTERNS = [
    (re.compile(r"\b(20\d\d)-(\d{1,2})-(\d{1,2})\b"), ("y", "m", "d")),
    (re.compile(_MONTH + r"\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(20\d\d))?\b", re.I), ("mon", "d", "y")),
    (re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?(?:\s+of)?\s+" + _MONTH + r"(?:,?\s+(20\d\d))?", re.I),
     ("d", "mon", "y")),
    (re.compile(r"\b(\d{1,2})[/.](\d{1,2})(?:[/.](20\d\d|\d\d))?\b"), ("a", "b", "y")),
]


def parse_return_date(text: str, today) -> "datetime.date | None":
    """The return date in an out-of-office reply: the latest date in the text from today up to six months
    ahead ("back on January 5", "returning 5/1", "until 2027-01-05"). None when there is none."""
    from datetime import date as _date
    found = []
    for rx, order in DATE_PATTERNS:
        for m in rx.finditer(text or ""):
            parts = dict(zip(order, m.groups()))
            try:
                if "mon" in parts:
                    month, day = MONTHS[parts["mon"].lower()[:3]], int(parts["d"])
                elif "a" in parts:
                    a, b = int(parts["a"]), int(parts["b"])
                    month, day = (a, b) if a <= 12 else (b, a)      # US first, then day/month
                else:
                    month, day = int(parts["m"]), int(parts["d"])
                year = int(parts["y"]) if parts.get("y") else today.year
                year = year + 2000 if year < 100 else year
                d = _date(year, month, day)
                if not parts.get("y") and d < today:
                    d = _date(year + 1, month, day)
            except (ValueError, KeyError):
                continue
            if today <= d <= today + timedelta(days=183):
                found.append(d)
    return max(found) if found else None


def is_auth_error(exc: BaseException) -> bool:
    """A sign-in failure (wrong password, app password revoked), as opposed to a server that is down."""
    if isinstance(exc, OAuthUnavailable):
        return False
    return isinstance(exc, (smtplib.SMTPAuthenticationError, OAuthError)) or bool(AUTH_ERROR.search(str(exc)))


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
                 unsubscribe_url: str = "", caps: Caps | None = None, seed_imap=None,
                 domain_checks=None, domain_daily_cap: int = DOMAIN_DAILY_CAP):
        self.dir = state_dir
        self.domain_checks = domain_checks    # gtm.domain_auth.DomainChecks: no SPF or DMARC, no sending
        self.domain_daily_cap = domain_daily_cap
        self.caps = caps or Caps()
        self.seed_imap = seed_imap            # placement tests: reads the seed inboxes (gtm/placement.py)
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
        state = self._boxstate()
        # A warmup score synced from the warmup partner (gtm/inboxkit.py) wins over the one saved with the key.
        return [SenderAccount(email=b.email, active=b.active and state.get(b.email, {}).get("status") != "suspended",
                              warmup_score=state.get(b.email, {}).get("warmup_score", b.warmup_score),
                              daily_limit=b.daily_limit,
                              raw={"provider": "native", "status": state.get(b.email, {}).get("status", "active"),
                                   "auth": b.auth, **({"source": b.source} if b.source else {})})
                for b in self.boxes.values()]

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
            state = self._boxstate()
            healthy = [e for e in senders if self._healthy(state, e)] or senders   # all resting: they wait
            load = self._pending_load()
            added = skipped = 0
            for lead in leads:
                addr = (lead.get("email") or "").lower()
                domain = addr.split("@")[-1]
                if not addr or addr in everywhere or addr in blocked or domain in blocked:
                    skipped += 1
                    continue
                n_variants = len(c["payload"]["sequences"][0]["steps"][0]["variants"])
                box = min(healthy, key=lambda e: (load.get(e, 0), healthy.index(e)))   # balanced
                load[box] = load.get(box, 0) + 1
                c["leads"][addr] = {"lead": lead, "step": 0,
                                    "next_at": HELD if c["payload"].get("driven") else self.clock().isoformat(),
                                    "mailbox": box,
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

    def pause_lead(self, campaign_id: str, lead_email: str, until: datetime) -> bool:
        """Hold a lead's next sequence email until `until` (an out-of-office lead who is away)."""
        with self._locked():
            c = self._load(campaign_id)
            entry = c["leads"].get(lead_email.lower())
            if entry is None or entry["status"] != "active":
                return False
            if datetime.fromisoformat(entry["next_at"]) < until:
                entry["next_at"] = until.isoformat()
                entry["paused_until"] = until.isoformat()
                self._store(c)
            return True

    def send_step(self, campaign_id: str, lead: dict, step: int, message: dict | None = None) -> bool:
        """Outreach trees: make email `step` (1-based) of the campaign due now for this lead, adding the lead
        first when needed. It goes out on the next tick, within every mailbox limit and the sending window.
        `message` ({subject, body}) is that person's own email and replaces the shared text for this step.
        False when the lead cannot get it (blocked, in another campaign, finished, replied or bounced)."""
        with self._locked():
            addr = (lead.get("email") or "").lower()
            if addr not in self._load(campaign_id)["leads"]:
                self.add_leads(campaign_id, [lead])
            c = self._load(campaign_id)
            entry = c["leads"].get(addr)
            steps = c["payload"]["sequences"][0]["steps"]
            if message and str(message.get("body") or "").strip() and step > len(steps):
                while len(steps) < step:
                    steps.append({"type": "email", "delay": 0, "variants": [{"subject": "", "body": " "}]})
            if entry is None or entry["status"] != "active" or not 1 <= step <= len(steps):
                return False
            entry["step"] = step - 1
            if message and str(message.get("body") or "").strip():
                entry.setdefault("overrides", {})[str(step)] = {
                    "subject": str(message.get("subject") or ""), "body": str(message.get("body") or "")}
            away = entry.get("paused_until")              # an out-of-office lead keeps its return date
            entry["next_at"] = max(self.clock(), datetime.fromisoformat(away)).isoformat() if away \
                else self.clock().isoformat()
            self._store(c)
            return True

    # ----- mailbox health ---------------------------------------------------------
    @staticmethod
    def _healthy(state: dict, address: str) -> bool:
        return state.get(address, {}).get("status", "active") == "active"

    def _pending_load(self) -> dict[str, int]:
        """Leads still in a sequence, per mailbox, across every campaign."""
        load: dict[str, int] = {}
        for c in self._all():
            for entry in c["leads"].values():
                if entry["status"] == "active":
                    load[entry["mailbox"]] = load.get(entry["mailbox"], 0) + 1
        return load

    def _counts(self, campaigns: list[dict]) -> dict[str, list[int]]:
        """Emails sent and bounces, per mailbox, over all time: [sent, bounced]."""
        out: dict[str, list[int]] = {}
        for c in campaigns:
            for entry in c["leads"].values():
                row = out.setdefault(entry["mailbox"], [0, 0])
                row[0] += len(entry["message_ids"])
                row[1] += entry["status"] == "bounced"
        return out

    def _set_status(self, state: dict, address: str, status: str, reason: str, *, hours: float = 0,
                    counts: dict | None = None) -> None:
        s = state.setdefault(address, {})
        s.update(status=status, reason=reason, status_at=self.clock().isoformat(),
                 rest_until=(self.clock() + timedelta(hours=hours)).isoformat() if hours else "")
        if counts is not None:
            s["health_baseline"] = list(counts.get(address, [0, 0]))   # judge only what is sent after this
        log.warning("Mailbox %s is now %s: %s", address, status, reason)

    def rest(self, address: str, reason: str, hours: float = REST_HOURS) -> None:
        """Stop sending from a mailbox for a while (a person or a placement test asks)."""
        address = address.lower()
        with self._locked():
            state = self._boxstate()
            if state.get(address, {}).get("status") == "suspended":
                return
            self._set_status(state, address, "resting", reason, hours=hours, counts=self._counts(self._all()))
            self._save_boxstate(state)
            self._rebalance(state)

    def _health(self, out: dict) -> None:
        """Wake rested mailboxes, rest those bouncing too much, and move leads off unhealthy ones."""
        t = self.clock()
        state = self._boxstate()
        campaigns = self._all()
        counts = self._counts(campaigns)
        for address in self.boxes:
            s = state.setdefault(address, {})
            status = s.get("status", "active")
            if status == "resting" and s.get("rest_until") and datetime.fromisoformat(s["rest_until"]) <= t:
                self._set_status(state, address, "active", "", counts=counts)
                status = "active"
            if status == "suspended" and s.get("status_at") and \
                    datetime.fromisoformat(s["status_at"]) + timedelta(hours=RETRY_SUSPENDED_HOURS) <= t:
                # Try again once a day: a fixed password sends again; one more failure suspends it again.
                self._set_status(state, address, "active", "trying again after a sign-in suspension", counts=counts)
                s["auth_failures"] = AUTH_FAILURES_TO_SUSPEND - 1
                status = "active"
            if status != "active":
                continue
            sent, bounced = counts.get(address, [0, 0])
            base_sent, base_bounced = (s.get("health_baseline") or [0, 0])[:2]
            sent, bounced = sent - base_sent, bounced - base_bounced
            if sent >= self.caps.min_sends_for_rates and bounced / sent >= self.caps.bounce_throttle:
                self._set_status(state, address, "resting", f"bounce rate {bounced / sent:.1%} from this mailbox",
                                 hours=REST_HOURS, counts=counts)
                out["rested"] = out.get("rested", 0) + 1
        self._save_boxstate(state)
        self._rebalance(state)

    def _auth_failed(self, state: dict, box: Mailbox, exc: BaseException) -> None:
        s = state.setdefault(box.email, {})
        s["auth_failures"] = int(s.get("auth_failures", 0)) + 1
        if s["auth_failures"] >= AUTH_FAILURES_TO_SUSPEND and s.get("status") != "suspended":
            fix = {"google_oauth": "connect the Google mailbox again",
                   "microsoft_oauth": "connect the Microsoft mailbox again"}.get(box.auth, "check the mailbox password")
            self._set_status(state, box.email, "suspended", f"sign-in failed {s['auth_failures']} times: {fix}")

    def _rebalance(self, state: dict) -> int:
        """Move leads off mailboxes that cannot send: all pending leads of a suspended one, and the leads of a
        resting one that have not had their first email (follow-ups wait to stay in the same thread)."""
        moved = 0
        load = self._pending_load()
        for c in self._all():
            senders = [e.lower() for e in c["payload"].get("email_list") or [] if e.lower() in self.boxes]
            healthy = [e for e in senders if self._healthy(state, e) and self.boxes[e].active]
            if not healthy:
                continue
            changed = False
            for entry in c["leads"].values():
                status = state.get(entry["mailbox"], {}).get("status", "active")
                if entry["status"] != "active" or status == "active" or entry["mailbox"] in healthy:
                    continue
                if status == "resting" and entry["step"] > 0:
                    continue
                target = min(healthy, key=lambda e: (load.get(e, 0), healthy.index(e)))
                load[entry["mailbox"]] = load.get(entry["mailbox"], 1) - 1
                load[target] = load.get(target, 0) + 1
                entry.setdefault("moved_from", []).append(entry["mailbox"])
                entry["mailbox"] = target
                moved += 1
                changed = True
            if changed:
                self._store(c)
        return moved

    def _blocked_domains(self) -> dict[str, list[str]]:
        """Sending domains that fail SPF or DMARC (gtm/domain_auth.py); none without domain checks."""
        if self.domain_checks is None:
            return {}
        try:
            return self.domain_checks.blocked({domain_of(b.email) for b in self.boxes.values() if b.active})
        except Exception as exc:  # noqa: BLE001 - a broken check must not stop sending from good domains
            log.warning("Domain checks failed: %s", exc)
            return {}

    def mailbox_health(self) -> dict:
        """Each mailbox's status and the warnings a person should see."""
        state = self._boxstate()
        boxes = {b.email: {"status": state.get(b.email, {}).get("status", "active") if b.active else "off",
                           "reason": state.get(b.email, {}).get("reason", ""),
                           "rest_until": state.get(b.email, {}).get("rest_until", "")} for b in self.boxes.values()}
        healthy = [e for e, v in boxes.items() if v["status"] == "active"]
        capacity = sum(self.boxes[e].daily_limit for e in healthy)
        need = sum(int(c.get("daily_limit") or 0) for c in self._all() if c["status"] == "active")
        warnings = []
        if len(healthy) < MIN_HEALTHY:
            warnings.append(f"only {len(healthy)} healthy sending mailbox{'es' if len(healthy) != 1 else ''} left "
                            f"of {len(boxes)}: add or fix mailboxes")
        elif need and (capacity - need) / capacity < MIN_SPARE_SHARE:
            warnings.append(f"less than 10% spare sending capacity ({capacity} emails a day across healthy "
                            f"mailboxes for {need} planned): add a mailbox or two")
        for e, v in boxes.items():
            if v["status"] == "suspended":
                warnings.append(f"{e} is suspended ({v['reason']})")
            provider = state.get(e, {}).get("provider_status", "")
            if provider in PROVIDER_NOT_SENDING:
                warnings.append(f"{e}: the mailbox provider reports it {provider.replace('_', ' ')}")
        for dom, why in self._blocked_domains().items():
            warnings.append(f"{dom} is not sending until its DNS is fixed: {'; '.join(why)}")
        return {"healthy": len(healthy), "total": len(boxes), "capacity": capacity, "need": need,
                "boxes": boxes, "warnings": warnings}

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
            self._health(out)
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
                if is_auth_error(exc):
                    self._auth_failed(state, box, exc)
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
                if kind == "auto":
                    back = parse_return_date(f"{msg.get('Subject', '')}\n{text}", self.clock().date())
                    if back:
                        row["return_date"] = back.isoformat()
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
        blocked = self._blocked_domains()
        by_domain: dict[str, int] = {}
        for e, s in state.items():
            by_domain[domain_of(e)] = by_domain.get(domain_of(e), 0) + len(s.get("sends", []))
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
                if box is None or not box.active or not self._healthy(state, box.email):
                    continue
                dom = domain_of(box.email)
                if dom in blocked or (self.domain_daily_cap and by_domain.get(dom, 0) >= self.domain_daily_cap):
                    continue
                s = state.setdefault(box.email, {})
                s.setdefault("sends", [])
                box_limit = ramp_limit(box, s, t)
                cap = min(box_limit, per_box_cap) if per_box_cap else box_limit
                if len(s["sends"]) >= box_limit or \
                        sum(1 for x in s["sends"] if x[1] == c["id"]) >= cap:
                    continue
                if s.get("next_ok_at") and datetime.fromisoformat(s["next_ok_at"]) > t:
                    continue
                step = steps[entry["step"]]
                variants = step["variants"]
                v = variants[min(entry["variant"], len(variants) - 1)]
                lead = entry["lead"]
                override = (entry.get("overrides") or {}).get(str(entry["step"] + 1))
                if override:
                    body, subject = override.get("body") or "", override.get("subject") or ""
                else:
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
                    if is_auth_error(exc):
                        self._auth_failed(state, box, exc)
                    continue
                s["auth_failures"] = 0
                if not entry["subject"]:
                    entry["subject"] = subject
                entry["message_ids"].append(msg["Message-ID"])
                entry["step"] += 1
                delay_days = int(step.get("delay") or 0)
                if entry["step"] < len(steps):
                    entry["next_at"] = HELD if c["payload"].get("driven") else \
                        (t + timedelta(days=max(1, delay_days))).isoformat()
                else:
                    entry["status"] = "completed"
                s["sends"].append([t.isoformat(), c["id"]])
                by_domain[dom] = by_domain.get(dom, 0) + 1
                s.setdefault("first_send_at", t.isoformat())
                sent_today += 1
                gap = EMAIL_GAP_MIN + self.rng.uniform(0, RANDOM_WAIT_MAX)
                s["next_ok_at"] = (t + timedelta(minutes=gap)).isoformat()
                out["sent"] += 1
                changed = True
            if changed:
                self._store(c)
        self._save_boxstate(state)
        if any(v.get("status") == "suspended" for v in state.values()):
            self._rebalance(state)
