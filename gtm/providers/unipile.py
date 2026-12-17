"""Unipile API v2 client (LinkedIn): accounts, profiles, relation requests, relations, chats, messages,
profile visits, follows and post reactions.

One Unipile application serves every client. Base URL https://api.unipile.com/v2, header X-API-KEY
(UNIPILE_API_KEY, read like every other key: a per-client value wins over the shared one). The key is
only ever sent in that header; it is never logged or put in an error message. Account-scoped calls are
/v2/{account_id}/...; field names follow Unipile's v2 OpenAPI spec.

Errors (v2 problem JSON with a `type`):
- 429 api/too_many_requests: Unipile's own limiter stopped the call before LinkedIn saw it -> Throttled
  (stop this account for the run, no pause; `retry_after` carries Unipile's wait).
- 403 provider/usage_limit_reached: LinkedIn's invitation limit -> InviteLimit (pause invitations).
- Other provider limits or restrictions -> PushBack (pause the account).
- 422 provider/unprocessable_entity "... in the past 3 weeks ...": this person cannot be invited again yet
  -> CannotInviteYet (skip the lead, not the account).
- A disconnected or locked account -> Disconnected (the client reconnects it in the app).
Nothing here was called against the live API from the build sandbox: run `gtm linkedin-check <client>`
once with the real key before the pilot. It only reads.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any
from urllib.parse import quote, unquote

import httpx2 as httpx

from gtm.providers.base import ProviderError

log = logging.getLogger(__name__)

BASE_URL = "https://api.unipile.com/v2"
INVITE_NOTE_MAX = 300
PROFILE_RE = re.compile(r"linkedin\.com/in/([^/?#\s]+)", re.I)
OK_STATUSES = {"running", "degraded", "partial"}
DISCONNECTED_MARKERS = ("disconnect", "credentials", "checkpoint", "account_locked", "account/", "auth/")
PUSHBACK_MARKERS = ("limit", "restricted", "too_many", "throttl", "forbidden_action")


class UnipileError(ProviderError):
    """A Unipile call failed."""


class Throttled(UnipileError):
    """Unipile's own rate limiter (429): wait, LinkedIn did not see the call."""

    def __init__(self, message: str, retry_after: float = 0):
        super().__init__(message)
        self.retry_after = retry_after


class PushBack(UnipileError):
    """LinkedIn limited or restricted the account: pause it."""


class InviteLimit(PushBack):
    """LinkedIn's invitation limit for this account: pause invitations only."""


class CannotInviteYet(UnipileError):
    """This person handled an invitation from the account in the past 3 weeks: skip the lead."""


class NotFound(UnipileError):
    """No such profile, chat or account."""


class Disconnected(UnipileError):
    """The LinkedIn account is signed out or locked in Unipile: the client reconnects it in the app."""


def public_identifier(url: str) -> str:
    """The public id from a linkedin.com/in/<id> URL, or '' when the URL is not a profile URL."""
    m = PROFILE_RE.search(url or "")
    return unquote(m.group(1)).strip().strip("/") if m else ""


def trim_note(text: str, limit: int = INVITE_NOTE_MAX) -> str:
    """Fit an invitation note into LinkedIn's limit without cutting a word (or, when possible, a sentence)."""
    text = re.sub(r"[ \t]+", " ", (text or "").strip())
    if len(text) <= limit:
        return text
    cut = text[:limit]
    end = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "), cut.rfind("\n"))
    if end >= limit * 0.6:
        return cut[:end + 1].strip()
    space = cut.rfind(" ")
    return (cut[:space] if space > 0 else cut).rstrip(" ,;:-")


def error_for(status: int, body: str, where: str, retry_after: str | None = None) -> UnipileError:
    """The exception for one failed call, from the status and the problem JSON's type and detail."""
    try:
        problem = json.loads(body) if body else {}
    except ValueError:
        problem = {}
    problem = problem if isinstance(problem, dict) else {}
    kind = str(problem.get("type") or "").lower()
    detail = str(problem.get("detail") or problem.get("title") or body or "")[:200]
    msg = f"Unipile {where} -> {status} {kind or ''}: {detail}".replace(" :", ":")
    low = f"{kind} {detail}".lower()
    if status == 429 or kind == "api/too_many_requests":
        try:
            wait = float(retry_after or 0)
        except ValueError:
            wait = 0.0
        return Throttled(msg, wait)
    if any(m in kind for m in DISCONNECTED_MARKERS) or "disconnected" in low:
        return Disconnected(msg)
    if status == 401:
        return UnipileError(f"Unipile refused the API key (401): check UNIPILE_API_KEY ({kind or 'unauthorized'})")
    if status == 403 and kind == "provider/usage_limit_reached":
        return InviteLimit(msg)
    if status == 422 and ("3 weeks" in low or "three weeks" in low):
        return CannotInviteYet(msg)
    if status == 404:
        return NotFound(msg)
    if kind.startswith("provider/") and any(m in low for m in PUSHBACK_MARKERS):
        return PushBack(msg)
    return UnipileError(msg)


def _data(payload: Any) -> list[dict]:
    if isinstance(payload, list):
        return payload
    return list((payload or {}).get("data") or [])


class Unipile:
    def __init__(self, api_key: str, http: httpx.Client | None = None, timeout: float = 30,
                 base_url: str = BASE_URL):
        self.base_url = base_url.rstrip("/")
        self._headers = {"X-API-KEY": api_key, "accept": "application/json"}
        self.http = http or httpx.Client(timeout=timeout)

    @classmethod
    def from_env(cls, client: str) -> "Unipile | None":
        """The client built from the saved key, or None when UNIPILE_API_KEY is missing."""
        from gtm.providers.factory import optional_secret
        key = optional_secret("UNIPILE_API_KEY", client)
        return cls(key) if key else None

    def __repr__(self) -> str:              # never show the key
        return f"Unipile({self.base_url})"

    # ----- transport -----------------------------------------------------------
    def _request(self, method: str, path: str, *, params: dict | None = None, json_body: Any = None) -> Any:
        url = f"{self.base_url}{path}"
        try:
            r = self.http.request(method, url, headers=self._headers, params=params, json=json_body)
        except httpx.TransportError as exc:
            raise UnipileError(f"Unipile {method} {path}: network error ({type(exc).__name__})") from None
        if r.status_code >= 400:
            raise error_for(r.status_code, r.text[:600], f"{method} {path}", r.headers.get("retry-after"))
        return r.json() if r.content else {}

    @staticmethod
    def _id(value: str) -> str:
        return quote(str(value), safe="")

    # ----- accounts ------------------------------------------------------------
    def accounts(self) -> list[dict]:
        return _data(self._request("GET", "/accounts/", params={"provider": "linkedin"}))

    def account(self, account_id: str) -> dict:
        return self._request("GET", f"/accounts/{self._id(account_id)}")

    @staticmethod
    def account_status(account: dict) -> str:
        """'ok' while Unipile runs the account; 'disconnected' when it errored, was signed out or locked."""
        status = str(account.get("status") or "").lower()
        if account.get("is_locked") or (status and status not in OK_STATUSES):
            return "disconnected"
        return "ok"

    # ----- people --------------------------------------------------------------
    def profile(self, account_id: str, user_id: str) -> dict:
        """A LinkedIn profile seen from the account. user_id: a member id (ACo...) or the public identifier."""
        return self._request("GET", f"/{self._id(account_id)}/users/{self._id(user_id)}")

    @staticmethod
    def member(profile: dict) -> dict:
        """What the runner needs from a profile: id, network distance, pending request, public id."""
        spec = profile.get("specifics") or {}
        distance = spec.get("network_distance") or profile.get("network_distance") or ""
        return {"id": str(profile.get("id") or spec.get("member_id") or ""),
                "member_id": str(spec.get("member_id") or ""),
                "public_identifier": str(profile.get("public_identifier") or ""),
                "network_distance": str(distance).upper(),
                "pending": str(spec.get("relation_request_status") or "").upper() == "PENDING"}

    @staticmethod
    def visit_token(profile: dict) -> str:
        """The token that reports a profile visit (when LinkedIn gives one)."""
        spec = profile.get("specifics") or {}
        return str(profile.get("notify_visit_token") or spec.get("notify_visit_token") or "")

    def visit_profile(self, account_id: str, token: str) -> dict:
        """Tell LinkedIn the account viewed the profile (the profile's notify_visit_token)."""
        return self._request("POST", f"/{self._id(account_id)}/users/visit-profile", params={"token": token})

    def follow(self, account_id: str, user_id: str) -> dict:
        """Follow a member (fails when the account already follows them)."""
        return self._request("POST", f"/{self._id(account_id)}/users/me/follow/{self._id(user_id)}")

    def latest_post(self, account_id: str, user_id: str) -> dict | None:
        """The member's newest post or share, or None."""
        posts = _data(self._request("GET", f"/{self._id(account_id)}/users/{self._id(user_id)}/posts",
                                    params={"limit": 1}))
        return posts[0] if posts else None

    def react(self, account_id: str, post_id: str, reaction: str = "linkedin_like") -> dict:
        return self._request("POST", f"/{self._id(account_id)}/posts/{self._id(post_id)}/reactions",
                             json_body={"reaction": reaction})

    def invite(self, account_id: str, user_id: str, note: str = "") -> dict:
        body: dict = {"user_id": user_id}
        note = trim_note(note)
        if note:
            body["message"] = note
        return self._request("POST", f"/{self._id(account_id)}/users/me/relation-requests", json_body=body)

    def sent_invitations(self, account_id: str, limit: int = 100) -> list[dict]:
        return _data(self._request("GET", f"/{self._id(account_id)}/users/me/relation-requests",
                                   params={"type": "sent", "limit": limit}))

    def relations(self, account_id: str, limit: int = 100) -> list[dict]:
        """The account's connections, newest first (first page only: checked every run)."""
        return _data(self._request("GET", f"/{self._id(account_id)}/users/me/relations", params={"limit": limit}))

    @staticmethod
    def relation_ids(rows: list[dict]) -> set[str]:
        ids = set()
        for r in rows:
            user = r.get("user") or {}
            for v in (user.get("id"), user.get("public_identifier"), (user.get("specifics") or {}).get("member_id")):
                if v:
                    ids.add(str(v))
        return ids

    # ----- chats ---------------------------------------------------------------
    def chat_with(self, account_id: str, user_id: str) -> list[dict]:
        """Existing 1to1 chats with a person: [{chat_id, has_history}]."""
        try:
            return _data(self._request("GET", f"/{self._id(account_id)}/users/{self._id(user_id)}/chat"))
        except NotFound:
            return []

    def start_chat(self, account_id: str, user_id: str, text: str) -> dict:
        data = self._request("POST", f"/{self._id(account_id)}/chats/send",
                             json_body={"text": text, "users_ids": [user_id]})
        return {"chat_id": str(data.get("chat_id") or ""), "message_id": str(data.get("message_id") or "")}

    def send_message(self, account_id: str, chat_id: str, text: str) -> dict:
        data = self._request("POST", f"/{self._id(account_id)}/chats/{self._id(chat_id)}/messages/send",
                             json_body={"text": text})
        return {"message_id": str(data.get("message_id") or "")}

    def chats(self, account_id: str, limit: int = 50) -> list[dict]:
        """The account's chats, most recent message first."""
        return _data(self._request("GET", f"/{self._id(account_id)}/chats", params={"limit": limit}))

    @staticmethod
    def chat_user(chat: dict) -> str:
        """The other person's user id in a 1to1 chat."""
        if (chat.get("user") or {}).get("id"):
            return str(chat["user"]["id"])
        for p in chat.get("participants") or []:
            if not p.get("is_self") and (p.get("user") or {}).get("id"):
                return str(p["user"]["id"])
        return ""

    def messages(self, account_id: str, chat_id: str, limit: int = 50) -> list[dict]:
        """A chat's messages, newest first: id, text, timestamp, is_sender (True = our account)."""
        return _data(self._request("GET", f"/{self._id(account_id)}/chats/{self._id(chat_id)}/messages",
                                   params={"limit": limit}))
