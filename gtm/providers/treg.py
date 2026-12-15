"""Treg (treg.to) adapter: a pay-per-call gateway that routes each lookup across many data
providers, cheapest expected cost first, and bills its own prepaid balance.

Used here as an email-finding step in the enrichment waterfall, under a spending rule:

    The average Treg cost per lead found must stay under GTM_TREG_MAX_COST_PER_1000
    (default $10 per 1,000 leads, i.e. 1 cent a lead).

The `TregBudget` enforces it before every call. Its allowance for the next lead is

    max_per_1000 / 1000 * (leads_found + 1)  -  total_spent

so a run starts with 1 cent per lookup (only the cheapest providers fit), and every lead found
for less than 1 cent banks the difference, which later lookups may spend on dearer providers.
After every call the running average is still under the target. That allowance is sent as
`X-Treg-Route-Max-Cost`, a hard ceiling Treg enforces server-side: a call that cannot fit is
refused with 402 `route_max_cost` and costs nothing. Treg's routed tools already try the
cheapest provider first and charge per-success providers nothing on a miss.

API facts (from Treg's own USAGE.md and source): POST https://treg.to/call/<endpoint id>,
header X-Treg-Token, cost reported in X-Treg-Cost-Micro (integer micro-USD, 1e-6 USD).
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import httpx2 as httpx

from gtm import activity
from gtm.leads import Lead, now
from gtm.providers.base import EnrichResult, ProviderError

log = logging.getLogger(__name__)

BASE_URL = "https://treg.to"
EMAIL_FIND = "treg.people.email.find"
MICRO = 1_000_000
MIN_CALL_MICRO = 1_000          # below $0.001 of allowance, don't bother calling
VERDICTS = {"valid": "verified", "catch_all": "catch_all"}


class TregBudget:
    """Persistent ledger of Treg spend and leads found, shared by every client and campaign
    (one Treg balance pays for all of them)."""

    def __init__(self, path: Path, max_per_1000_usd: float, max_per_lead_usd: float):
        if max_per_1000_usd <= 0:
            raise ValueError("The Treg cost target per 1,000 leads must be positive.")
        self.path = path
        self.target_micro_per_lead = max_per_1000_usd * MICRO / 1000
        self.max_per_lead_micro = int(max_per_lead_usd * MICRO)

    def load(self) -> dict:
        if self.path.exists():
            return json.loads(self.path.read_text())
        return {"spent_micro": 0, "leads": 0, "calls": 0, "by_client": {}}

    def allowance_micro(self) -> int:
        s = self.load()
        headroom = int(self.target_micro_per_lead * (s["leads"] + 1)) - s["spent_micro"]
        return max(0, min(headroom, self.max_per_lead_micro))

    def record(self, *, cost_micro: int, found: bool, client: str) -> None:
        s = self.load()
        s["spent_micro"] += cost_micro
        s["leads"] += int(found)
        s["calls"] += 1
        c = s["by_client"].setdefault(client, {"spent_micro": 0, "leads": 0})
        c["spent_micro"] += cost_micro
        c["leads"] += int(found)
        s["updated_at"] = now()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(s, indent=2))
        tmp.replace(self.path)

    def summary(self) -> str:
        s = self.load()
        avg = s["spent_micro"] / s["leads"] * 1000 / MICRO if s["leads"] else 0.0
        return (f"Treg: {s['leads']} leads for ${s['spent_micro'] / MICRO:.2f} "
                f"(${avg:.2f} per 1,000; target under ${self.target_micro_per_lead * 1000 / MICRO:.2f}); "
                f"next lookup may spend up to ${self.allowance_micro() / MICRO:.4f}")


@dataclass
class TregAnswer:
    status: int
    body: dict
    cost_micro: int


class TregClient:
    def __init__(self, token: str, http: httpx.Client | None = None, retries: int = 3,
                 sleep: Callable[[float], None] = time.sleep):
        self.headers = {"X-Treg-Token": token, "Content-Type": "application/json"}
        self.http = http or httpx.Client(timeout=120)
        self.retries, self.sleep = retries, sleep

    def call(self, endpoint: str, body: dict, *, max_cost_micro: int, headers: dict | None = None) -> TregAnswer:
        hdrs = {**self.headers, "X-Treg-Route-Max-Cost": f"{max_cost_micro / MICRO:.6f}", **(headers or {})}
        for attempt in range(self.retries + 1):
            try:
                with activity.waiting("Treg", endpoint):
                    r = self.http.post(f"{BASE_URL}/call/{endpoint}", headers=hdrs, json=body)
            except httpx.TransportError as e:
                if attempt == self.retries:
                    raise ProviderError(f"Treg {endpoint}: {e}") from e
                self.sleep(2 ** attempt)
                continue
            # 429 rate limit, 503 provider_capacity_unavailable: uncharged, retry after the hint.
            if r.status_code in (429, 503) and attempt < self.retries:
                self.sleep(min(float(r.headers.get("retry-after", 2 ** attempt)), 60))
                continue
            try:
                data = r.json() if r.content else {}
            except ValueError:
                data = {"text": r.text[:300]}
            cost = r.headers.get("x-treg-cost-micro")
            if cost is None:
                meta = data.get("_treg") or {} if isinstance(data, dict) else {}
                cost = meta.get("charged_micro") or meta.get("reserved_micro") or 0
            return TregAnswer(r.status_code, data if isinstance(data, dict) else {"data": data}, int(cost))
        raise ProviderError(f"Treg {endpoint}: retries exhausted")


def _error(answer: TregAnswer) -> str:
    detail = answer.body.get("detail", answer.body)
    return detail.get("error", "") if isinstance(detail, dict) else str(detail)


def find_body(lead: Lead) -> dict | None:
    """Request for treg.people.email.find: name + domain, or LinkedIn URL, or both."""
    body: dict = {}
    if lead.company_domain:
        body["domain"] = lead.company_domain
    masked = "*" in lead.last_name           # Apollo hides last names on some plans
    if lead.first_name and lead.last_name and not masked and lead.company_domain:
        body["first_name"], body["last_name"] = lead.first_name, lead.last_name
    if lead.linkedin_url:
        body["linkedin_url"] = lead.linkedin_url
    if "linkedin_url" not in body and "first_name" not in body:
        return None
    return body


class TregEnricher:
    """Finds work emails through Treg's routed waterfall, within the cost-per-1,000 rule.

    Each hit is checked by Treg in the same call (X-Treg-Route-Verify: strict): an address the
    checker calls invalid is not returned and the next provider is asked. The verdict is kept
    on the lead, so a `valid` address skips the separate Instantly verification.
    """

    name = "treg"

    def __init__(self, client: TregClient, budget: TregBudget, account: str):
        self.spent_micro = 0          # this run's Treg cost, reported as spend
        self.stop_at: float | None = None   # time.monotonic() deadline: leads left wait for the next run
        self.client, self.budget, self.account = client, budget, account

    def enrich(self, leads: list[Lead], max_credits: int) -> EnrichResult:
        result = EnrichResult()
        stopped = ""
        activity.step("list_builder", "Looking up work emails (Treg)", total=len(leads), unit="leads")
        for i, lead in enumerate(leads):
            activity.progress(i)
            body = find_body(lead)
            if body is None:
                continue                                    # nothing to look up with: a true miss
            if not stopped and self.stop_at is not None and time.monotonic() >= self.stop_at:
                stopped = "time limit for this run"
            allowance = self.budget.allowance_micro()
            if stopped or allowance < MIN_CALL_MICRO:
                stopped = stopped or "average-cost rule"
                result.skipped.add(lead.key)
                continue
            answer = self.client.call(EMAIL_FIND, body, max_cost_micro=allowance,
                                      headers={"X-Treg-Route-Verify": "strict"})
            if answer.status == 402 and _error(answer) == "route_max_cost":
                result.skipped.add(lead.key)                # no provider fits the allowance: uncharged
                continue
            if answer.status == 402:                        # insufficient_balance or spend limit
                stopped = _error(answer) or "payment required"
                result.skipped.add(lead.key)
                continue
            if answer.status >= 400:
                raise ProviderError(f"Treg {EMAIL_FIND} -> {answer.status}: {str(answer.body)[:300]}")
            output = answer.body.get("output") or {}
            meta = answer.body.get("_treg") or {}
            email = (output.get("email") or "").strip().lower()
            pending = answer.status == 202 or meta.get("outcome") == "pending"
            self.spent_micro += answer.cost_micro
            self.budget.record(cost_micro=answer.cost_micro, found=bool(email) and not pending,
                               client=self.account)
            if pending:
                result.skipped.add(lead.key)
                continue
            if email:
                result.emails[lead.key] = email
                verdict = ((meta.get("verification") or {}).get("verdict") or "").lower()
                if verdict in VERDICTS:
                    result.verifications[lead.key] = VERDICTS[verdict]
        if stopped:
            log.warning("Treg lookups stopped: %s. %s", stopped, self.budget.summary())
        result.note = stopped
        return result
