"""Unipile API v2 client (LinkedIn): accounts, profiles, relation requests, relations, chats, messages,
profile visits, follows and post reactions; and, for the Signal Scout (gtm/signals.py), the read-only
searches: posts, a post's reactions and comments, a user's or company page's posts, companies, people,
jobs, search parameters and Sales Navigator people.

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


PHOTO_KEYS = ("profile_picture_url", "profile_picture_url_large", "picture_url", "photo_url")
LOGO_KEYS = ("logo", "logo_url", "logo_large", "profile_picture_url", "picture_url", "company_picture_url",
             "company_logo", "company_logo_url")


def _first_url(*rows: Any, keys: tuple[str, ...]) -> str:
    for row in rows:
        if not isinstance(row, dict):
            continue
        for k in keys:
            v = row.get(k)
            if isinstance(v, dict):                  # some rows nest the picture as {"url": ...}
                v = v.get("url")
            if isinstance(v, str) and v.strip().lower().startswith(("https://", "http://")):
                return v.strip()
    return ""


def profile_photo(profile: Any) -> str:
    """A member's photo from a Unipile user, search row or post author: `profile_picture_url` (small, what a
    list shows), else `profile_picture_url_large`. Read defensively: LinkedIn leaves it out for some members."""
    if not isinstance(profile, dict):
        return ""
    return _first_url(profile, profile.get("specifics"), profile.get("author"), keys=PHOTO_KEYS)


def company_logo(profile: Any) -> str:
    """The current company's logo from a profile's experience entries (the job with no end date, else the
    first), when LinkedIn gives one."""
    if not isinstance(profile, dict):
        return ""
    spec = profile.get("specifics") if isinstance(profile.get("specifics"), dict) else {}
    exp = None
    for holder in (spec, profile):
        for k in ("experience", "work_experience"):
            if isinstance(holder.get(k), list):
                exp = holder[k]
                break
        if exp is not None:
            break
    jobs = [e for e in exp or [] if isinstance(e, dict)]
    current = next((e for e in jobs if not (e.get("ended_on") or e.get("end"))), jobs[0] if jobs else None)
    if not current:
        return ""
    return _first_url(current.get("company"), current, keys=LOGO_KEYS)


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


def page(payload: Any) -> tuple[list[dict], str]:
    """(items, next_cursor) of one list page; a missing cursor means the last page."""
    items = [x for x in _data(payload) if isinstance(x, dict)]
    cursor = payload.get("next_cursor") if isinstance(payload, dict) else None
    return items, str(cursor or "")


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
    def photo(profile: dict) -> str:
        """The member's profile photo link from a profile or search row ('' when LinkedIn gives none)."""
        return profile_photo(profile)

    @staticmethod
    def company_logo(profile: dict) -> str:
        """The logo of the member's current company, when the profile's experience carries one."""
        return company_logo(profile)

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

    # ----- signal searches (read only; each is one call against the account's daily search budget) -------
    def search_posts(self, account_id: str, keywords: str = "", *, sort_by: str = "DATE",
                     date_posted: str = "PAST_WEEK", posted_by_company: list[str] | None = None,
                     posted_by_member: list[str] | None = None, limit: int = 5, cursor: str = "") -> dict:
        """POST /linkedin/search/posts: posts matching `keywords`, newest first, from the past week."""
        body: dict = {"sort_by": sort_by}
        if keywords:
            body["keywords"] = keywords
        if date_posted:
            body["date_posted"] = date_posted
        by = {k: v for k, v in (("company", posted_by_company), ("member", posted_by_member)) if v}
        if by:
            body["posted_by"] = by
        params: dict = {"limit": max(1, min(int(limit), 49))}
        if cursor:
            params["cursor"] = cursor
        return self._request("POST", f"/{self._id(account_id)}/linkedin/search/posts", params=params, json_body=body)

    def post_reactions(self, account_id: str, post_id: str, limit: int = 50, cursor: str = "") -> dict:
        """GET /posts/{post_id}/reactions: who reacted (sender), one page."""
        params: dict = {"limit": limit, **({"cursor": cursor} if cursor else {})}
        return self._request("GET", f"/{self._id(account_id)}/posts/{self._id(post_id)}/reactions", params=params)

    def post_comments(self, account_id: str, post_id: str, limit: int = 50, cursor: str = "") -> dict:
        """GET /posts/{post_id}/comments: who commented (author), most recent first, one page."""
        params: dict = {"limit": limit, "sort_by": "MOST_RECENT", **({"cursor": cursor} if cursor else {})}
        return self._request("GET", f"/{self._id(account_id)}/posts/{self._id(post_id)}/comments", params=params)

    def user_posts(self, account_id: str, user_id: str, limit: int = 5, cursor: str = "") -> dict:
        """GET /users/{user_id}/posts: a member's posts, or a company page's when user_id is its numeric id."""
        params: dict = {"limit": limit, **({"cursor": cursor} if cursor else {})}
        return self._request("GET", f"/{self._id(account_id)}/users/{self._id(user_id)}/posts", params=params)

    def user_profile(self, account_id: str, user_id: str, sections: tuple[str, ...] = ("linkedin_experience_preview",)
                     ) -> dict:
        """GET /users/{user_id} with the first few experience entries (current title, company, its size)."""
        params = {"with_sections": list(sections)} if sections else None
        return self._request("GET", f"/{self._id(account_id)}/users/{self._id(user_id)}", params=params)

    def search_companies(self, account_id: str, keywords: str, cursor: str = "") -> dict:
        """POST /linkedin/search/companies (classic)."""
        return self._request("POST", f"/{self._id(account_id)}/linkedin/search/companies",
                             params={"cursor": cursor} if cursor else None, json_body={"keywords": keywords})

    def search_people(self, account_id: str, *, keywords: str = "", title: str = "",
                      current_company: list[str] | None = None, location: list[str] | None = None,
                      cursor: str = "") -> dict:
        """POST /linkedin/search/people (classic). `title` goes to advanced_keywords.title; companies and
        locations are search parameter ids."""
        body: dict = {}
        if keywords:
            body["keywords"] = keywords
        if title:
            body["advanced_keywords"] = {"title": title}
        if current_company:
            body["current_company"] = list(current_company)
        if location:
            body["location"] = list(location)
        return self._request("POST", f"/{self._id(account_id)}/linkedin/search/people",
                             params={"cursor": cursor} if cursor else None, json_body=body)

    def search_jobs(self, account_id: str, keywords: str, *, location: list[str] | None = None,
                    sort_by: str = "DATE", date_posted: str = "PAST_WEEK", limit: int = 25, offset: int = 0) -> dict:
        """POST /linkedin/search/jobs: open job postings, newest first."""
        body: dict = {"keywords": keywords, "sort_by": sort_by}
        if date_posted:
            body["date_posted"] = date_posted
        if location:
            body["location"] = list(location)
        params: dict = {"limit": max(1, min(int(limit), 100)), **({"offset": offset} if offset else {})}
        return self._request("POST", f"/{self._id(account_id)}/linkedin/search/jobs", params=params, json_body=body)

    def search_parameters(self, account_id: str, kind: str, keywords: str, limit: int = 3) -> list[dict]:
        """GET /linkedin/search/parameters: ids for LOCATION, COMPANY, INDUSTRY ... filters ({id, name})."""
        return _data(self._request("GET", f"/{self._id(account_id)}/linkedin/search/parameters",
                                   params={"type": kind, "keywords": keywords, "limit": limit}))

    def sales_search_people(self, account_id: str, *, changed_jobs: bool = True, titles: list[str] | None = None,
                            keywords: str = "", limit: int = 25, offset: int = 0) -> dict:
        """POST /linkedin/sales-navigator/search/people. `changed_jobs` is Sales Navigator's "Recent updates /
        Changed jobs" filter; job titles may be given in plain text."""
        body: dict = {}
        if changed_jobs:
            body["changed_jobs"] = True
        if titles:
            body["current_job_title"] = {"include": list(titles)}
        if keywords:
            body["keywords"] = keywords
        params: dict = {"limit": max(1, min(int(limit), 100)), **({"offset": offset} if offset else {})}
        return self._request("POST", f"/{self._id(account_id)}/linkedin/sales-navigator/search/people",
                             params=params, json_body=body)

    @staticmethod
    def products(account: dict) -> set[str]:
        """The LinkedIn products the account runs (from metadata.products_connection_status, e.g. a Sales
        Navigator key), lower-case. Empty when Unipile does not say."""
        status = ((account or {}).get("metadata") or {}).get("products_connection_status") or {}
        if not isinstance(status, dict):
            return set()
        return {str(k).lower() for k, v in status.items() if str(v).lower() == "running"}
