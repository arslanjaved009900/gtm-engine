"""Instantly v2 adapter: email verification, sender accounts, campaigns, leads, analytics.

Body field names match Instantly's v2 API (campaign_schedule, sequences/steps/variants,
email_list, daily_limit, skip_if_in_workspace, verification_status, next_starting_after).
The REST paths in ENDPOINTS could not be checked against the live docs from the build
sandbox: run `gtm doctor <client>` once with a real key before the pilot. It only reads.
"""

from __future__ import annotations

import time
from html import escape
from typing import Callable

from gtm.leads import Verification
from gtm.providers.base import CampaignStats, ProviderError, SenderAccount
from gtm.providers.http import JsonClient

BASE_URL = "https://api.instantly.ai/api/v2"
ENDPOINTS = {
    "verify": "/email-verification",
    "verify_status": "/email-verification/{email}",
    "accounts": "/accounts",
    "campaigns": "/campaigns",
    "campaign": "/campaigns/{id}",
    "activate": "/campaigns/{id}/activate",
    "pause": "/campaigns/{id}/pause",
    "add_leads": "/leads/add",
    "analytics": "/campaigns/analytics",
    "step_analytics": "/campaigns/analytics/steps",
    "emails": "/emails",
    "reply": "/emails/reply",
    "interest": "/leads/update-interest-status",
    "blocklist": "/block-lists-entries",
}
# Instantly's lead interest values (lt_interest_status).
INTEREST = {"interested": 1, "out_of_office": 0, "not_interested": -1, "wrong_person": -2}
LEADS_PER_REQUEST = 100
PENDING_POLLS = 5


def _int(d: dict, *keys: str) -> int:
    for k in keys:
        if d.get(k) is not None:
            try:
                return int(d[k])
            except (TypeError, ValueError):
                pass
    return 0


def parse_verification(data: dict) -> Verification:
    status = str(data.get("verification_status") or "").lower()
    catch_all = data.get("catch_all")
    if status in ("invalid", "pending"):
        return status  # type: ignore[return-value]
    if status in ("verified", "valid"):
        return "catch_all" if catch_all in (True, "true", "yes") else "verified"
    if status == "risky":
        return "risky"
    return "unknown"


class Instantly:
    def __init__(self, api_key: str, client: JsonClient | None = None,
                 sleep: Callable[[float], None] = time.sleep):
        self.api = client or JsonClient(BASE_URL, {"Authorization": f"Bearer {api_key}"}, vendor="Instantly")
        self.sleep = sleep

    # ----- verification -------------------------------------------------------
    def verify(self, email: str) -> Verification:
        result = parse_verification(self.api.request("POST", ENDPOINTS["verify"], json={"email": email}))
        polls = 0
        while result == "pending" and polls < PENDING_POLLS:
            self.sleep(3 * (polls + 1))
            polls += 1
            result = parse_verification(
                self.api.request("GET", ENDPOINTS["verify_status"].format(email=email)))
        return result

    # ----- accounts -----------------------------------------------------------
    def list_accounts(self) -> list[SenderAccount]:
        accounts, cursor = [], None
        while True:
            params = {"limit": 100, **({"starting_after": cursor} if cursor else {})}
            data = self.api.request("GET", ENDPOINTS["accounts"], params=params)
            for a in data.get("items") or []:
                score = a.get("stat_warmup_score")
                accounts.append(SenderAccount(
                    email=(a.get("email") or "").lower(),
                    active=a.get("status") == 1,
                    warmup_score=int(score) if score is not None else None,
                    daily_limit=a.get("daily_limit"), raw=a))
            cursor = data.get("next_starting_after")
            if not cursor:
                return accounts

    # ----- campaigns ----------------------------------------------------------
    def create_campaign(self, payload: dict) -> str:
        data = self.api.request("POST", ENDPOINTS["campaigns"], json=payload)
        if not data.get("id"):
            raise ProviderError(f"Instantly created no campaign id: {str(data)[:200]}")
        return data["id"]

    def add_leads(self, campaign_id: str, leads: list[dict]) -> dict:
        totals: dict[str, int] = {}
        for i in range(0, len(leads), LEADS_PER_REQUEST):
            data = self.api.request("POST", ENDPOINTS["add_leads"], json={
                "campaign_id": campaign_id, "leads": leads[i:i + LEADS_PER_REQUEST],
                "skip_if_in_workspace": True, "skip_if_in_campaign": True,
            })
            for k, v in data.items():
                if isinstance(v, int):
                    totals[k] = totals.get(k, 0) + v
        return totals

    def activate(self, campaign_id: str) -> None:
        self.api.request("POST", ENDPOINTS["activate"].format(id=campaign_id))

    def pause(self, campaign_id: str) -> None:
        self.api.request("POST", ENDPOINTS["pause"].format(id=campaign_id))

    def update_campaign(self, campaign_id: str, fields: dict) -> dict:
        """PATCH campaign settings; returns the campaign as Instantly now has it."""
        return self.api.request("PATCH", ENDPOINTS["campaign"].format(id=campaign_id), json=fields) or {}

    def set_daily_limit(self, campaign_id: str, daily_limit: int) -> None:
        self.api.request("PATCH", ENDPOINTS["campaign"].format(id=campaign_id), json={"daily_limit": daily_limit})

    def campaign_stats(self, campaign_id: str) -> CampaignStats:
        data = self.api.request("GET", ENDPOINTS["analytics"], params={"id": campaign_id})
        row = (data[0] if data else {}) if isinstance(data, list) else data
        return CampaignStats(
            sent=_int(row, "emails_sent_count", "sent"),
            bounced=_int(row, "bounced_count", "bounced"),
            complaints=_int(row, "spam_complaints_count", "complaints_count", "spam_count"),
            unsubscribed=_int(row, "unsubscribed_count"),
            replies=_int(row, "reply_count", "replies_count"),
            raw=row)

    # ----- Phase 3: replies and per-step results ------------------------------
    def step_stats(self, campaign_id: str) -> list[dict]:
        """Sent and replies per step and variant (variant 0 = A)."""
        data = self.api.request("GET", ENDPOINTS["step_analytics"], params={"campaign_id": campaign_id})
        rows = data if isinstance(data, list) else data.get("items") or []
        return [{"step": r.get("step"), "variant": r.get("variant"), "sent": _int(r, "sent"),
                 "replies": _int(r, "unique_replies", "replies")} for r in rows]

    def list_replies(self, campaign_id: str, limit: int = 100) -> list[dict]:
        """Received emails (replies) for one campaign, newest first."""
        out, cursor = [], None
        while len(out) < limit:
            params = {"campaign_id": campaign_id, "email_type": "received", "limit": min(100, limit - len(out)),
                      **({"starting_after": cursor} if cursor else {})}
            data = self.api.request("GET", ENDPOINTS["emails"], params=params)
            for e in data.get("items") or []:
                body = e.get("body") or {}
                out.append({
                    "id": e.get("id") or "", "thread_id": e.get("thread_id") or "",
                    "from": (e.get("from_address_email") or e.get("lead") or "").lower(),
                    "lead_email": (e.get("lead") or e.get("from_address_email") or "").lower(),
                    "eaccount": e.get("eaccount") or "", "subject": e.get("subject") or "",
                    "text": (body.get("text") or e.get("content_preview") or "")[:4000],
                    "sent_at": e.get("timestamp_email") or e.get("timestamp_created") or "",
                })
            cursor = data.get("next_starting_after")
            if not cursor:
                break
        return out

    def send_reply(self, *, reply_to_id: str, eaccount: str, subject: str, text: str) -> None:
        html = "".join(f"<p>{escape(line)}</p>" if line else "<br>" for line in text.split("\n"))
        self.api.request("POST", ENDPOINTS["reply"], json={
            "reply_to_uuid": reply_to_id, "eaccount": eaccount,
            "subject": subject if subject.lower().startswith("re:") else f"Re: {subject}".strip(),
            "body": {"text": text, "html": html}})

    def set_interest(self, campaign_id: str, lead_email: str, category: str) -> None:
        if category not in INTEREST:
            return
        self.api.request("POST", ENDPOINTS["interest"], json={
            "campaign_id": campaign_id, "lead_email": lead_email, "interest_value": INTEREST[category]})

    def block(self, value: str) -> None:
        """Add an email or domain to the workspace blocklist: never contacted again."""
        self.api.request("POST", ENDPOINTS["blocklist"], json={"bl_value": value})
