"""Vendor-neutral interfaces. Swapping Apollo or Instantly for another tool means
writing one adapter that satisfies these protocols; no agent code changes."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from gtm.leads import Lead, Verification
from gtm.schemas import SearchFilters


class ProviderError(RuntimeError):
    """A vendor API call failed after retries."""


@dataclass
class SearchPage:
    leads: list[Lead]
    total: int
    page: int
    has_more: bool


@dataclass
class EnrichResult:
    emails: dict[str, str] = field(default_factory=dict)   # lead key -> email
    credits_spent: int = 0                                 # the brief's data credits (Apollo)
    skipped: set[str] = field(default_factory=set)         # not looked up (budget, limits): retry later
    verifications: dict[str, Verification] = field(default_factory=dict)  # checked by the provider
    # lead key -> who the provider says the person is (first_name, last_name, linkedin_url, title): fills in
    # what the lead does not know yet, such as a surname the people search masked
    people: dict[str, dict] = field(default_factory=dict)
    note: str = ""


@dataclass
class SenderAccount:
    email: str
    active: bool
    warmup_score: int | None
    daily_limit: int | None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class CampaignStats:
    sent: int = 0
    bounced: int = 0
    complaints: int = 0
    unsubscribed: int = 0
    replies: int = 0
    raw: dict[str, Any] = field(default_factory=dict)


class PeopleSource(Protocol):
    name: str

    def search(self, filters: SearchFilters, page: int) -> SearchPage: ...


class Enricher(Protocol):
    name: str

    def enrich(self, leads: list[Lead], max_credits: int) -> EnrichResult: ...


class Verifier(Protocol):
    def verify(self, email: str) -> Verification: ...


class Sender(Protocol):
    def list_accounts(self) -> list[SenderAccount]: ...

    def create_campaign(self, payload: dict) -> str: ...

    def add_leads(self, campaign_id: str, leads: list[dict]) -> dict: ...

    def activate(self, campaign_id: str) -> None: ...

    def pause(self, campaign_id: str) -> None: ...

    def set_daily_limit(self, campaign_id: str, daily_limit: int) -> None: ...

    def campaign_stats(self, campaign_id: str) -> CampaignStats: ...
