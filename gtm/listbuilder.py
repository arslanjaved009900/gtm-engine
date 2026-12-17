"""List Builder: campaign ICP filters -> searched, deduped, suppressed, enriched, verified leads.

Order is chosen to spend as little as possible:
  1. Search (free) and drop anything suppressed, duplicated or over the per-company cap.
  2. Enrich only the survivors, through a waterfall of enrichers, under the brief's credit cap.
  3. Verify every email. Only verified addresses (and catch-alls, if the brief allows) move on.
The run is resumable: the next search page and credits spent are kept in list_state.json.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

from gtm import activity
from gtm.events import EventLog
from gtm.leads import Lead, LeadStore
from gtm.providers.base import Enricher, PeopleSource, Verifier
from gtm.schemas import CampaignBrief, SearchFilters

log = logging.getLogger(__name__)

MAX_PAGES_PER_RUN = 20
EMAIL_RE = re.compile(r"^[^@\s]+@([^@\s]+\.[a-z]{2,})$", re.I)


FREE_MAIL = {"gmail.com", "googlemail.com", "yahoo.com", "hotmail.com", "outlook.com", "live.com", "icloud.com",
             "me.com", "aol.com", "proton.me", "protonmail.com", "gmx.com", "yandex.com", "mail.com", "msn.com"}


def company_key(lead: Lead) -> str:
    """The company a lead belongs to, for the per-company cap: its domain, else its name."""
    return lead.company_domain or lead.company_name.strip().lower()


@dataclass
class Suppression:
    emails: set[str] = field(default_factory=set)
    domains: set[str] = field(default_factory=set)

    @classmethod
    def load(cls, *files: Path, extra_domains: list[str] = ()) -> "Suppression":
        s = cls(domains={_clean_domain(d) for d in extra_domains if d.strip()})
        for path in files:
            if not path.exists():
                continue
            for line in path.read_text().splitlines():
                entry = line.split("#")[0].strip().lower()
                if "@" in entry:
                    s.emails.add(entry)
                elif entry:
                    s.domains.add(_clean_domain(entry))
        return s

    def blocks(self, lead: Lead) -> str:
        if lead.email and lead.email.lower() in self.emails:
            return "suppressed email"
        domains = {lead.company_domain}
        if lead.email and (m := EMAIL_RE.match(lead.email)):
            domains.add(m.group(1).lower())
        for d in domains:
            if d and any(d == s or d.endswith("." + s) for s in self.domains):
                return f"suppressed domain {d}"
        return ""


def _clean_domain(text: str) -> str:
    return re.sub(r"^(https?://)?(www\.)?", "", text.strip().lower()).split("/")[0]


@dataclass
class ListReport:
    searched: int = 0
    added: int = 0
    skipped_duplicates: int = 0
    rejected: dict[str, int] = field(default_factory=dict)
    enriched: int = 0
    no_email: int = 0
    verified: int = 0
    credits_spent: int = 0
    credits_left: int = 0
    waiting: int = 0
    exhausted: bool = False
    companies_described: int = 0     # companies looked up for facts this run
    prescored: int = 0               # leads scored before their email was looked up
    prequalified: int = 0            # of those, how many fit (only these get an email lookup)
    notes: list[str] = field(default_factory=list)

    def reject(self, reason: str) -> None:
        bucket = reason.split(" ")[0] if reason.startswith("suppressed") else reason
        self.rejected[bucket] = self.rejected.get(bucket, 0) + 1


class ListBuilder:
    def __init__(self, *, client: str, campaign: str, leads: LeadStore, source: PeopleSource,
                 enrichers: list[Enricher], verifier: Verifier, events: EventLog,
                 suppression: Suppression, known_keys: set[str], known_emails: set[str],
                 max_per_company: int, companies=None, prequalify=None, unverified_ok: bool = False,
                 blocked: set[str] | None = None):
        self.client, self.campaign = client, campaign
        self.leads, self.source, self.enrichers, self.verifier = leads, source, enrichers, verifier
        self.events, self.suppression = events, suppression
        self.known_keys, self.known_emails = known_keys, known_emails
        self.max_per_company = max_per_company
        self.companies, self.prequalify = companies, prequalify
        self.unverified_ok = unverified_ok           # LinkedIn-only: no email goes out, so no verifier is needed
        self.blocked = blocked or set()              # an agent's people the client rejected (gtm/agentspec.py)

    def _rejected_by_client(self, lead: Lead) -> bool:
        if not self.blocked:
            return False
        from gtm.agentspec import lead_keys
        return bool(lead_keys(lead) & self.blocked)

    def _emit(self, type: str, **data) -> None:
        self.events.emit(type, client=self.client, campaign=self.campaign, actor="list_builder", data=data)

    # ----- step 1: search -------------------------------------------------------
    def search(self, filters: SearchFilters, limit: int, all_leads: list[Lead], report: ListReport) -> None:
        state = self.leads.state()
        page = state.get("next_page", 1)
        if state.get("exhausted"):
            report.exhausted = True
            return
        keys = self.known_keys | {lead.key for lead in all_leads}
        per_company: dict[str, int] = {}
        for lead in all_leads:
            if lead.status != "rejected" and company_key(lead):
                per_company[company_key(lead)] = per_company.get(company_key(lead), 0) + 1
        exclude = [k.lower() for k in filters.exclude_keywords if k.strip()]

        activity.step("list_builder", f"Searching for people ({self.source.name})", total=limit, unit="new leads")
        for _ in range(MAX_PAGES_PER_RUN):
            activity.progress(report.added)
            if report.added >= limit:
                break
            result = self.source.search(filters, page)
            report.searched += len(result.leads)
            self._emit("list.search_page", source=self.source.name, page=page, results=len(result.leads),
                       total=result.total)
            for lead in result.leads:
                if report.added >= limit:
                    break
                if lead.key in keys:
                    report.skipped_duplicates += 1
                    continue
                keys.add(lead.key)
                reason = self.suppression.blocks(lead)
                haystack = f"{lead.title} {lead.company_name}".lower()
                if not reason and self._rejected_by_client(lead):
                    reason = "rejected by you"
                if not reason and any(k in haystack for k in exclude):
                    reason = "excluded keyword"
                if not reason and (not lead.first_name or not (lead.company_domain or lead.linkedin_url)):
                    reason = "missing name or company domain"
                if not reason and per_company.get(company_key(lead), 0) >= self.max_per_company:
                    reason = "company cap reached"
                if reason:
                    lead.reject(reason)
                    report.reject(reason)
                else:
                    per_company[company_key(lead)] = per_company.get(company_key(lead), 0) + 1
                    report.added += 1
                all_leads.append(lead)
            page += 1
            if not result.has_more:
                report.exhausted = True
                break
        self.leads.save_state({**self.leads.state(), "next_page": page, "exhausted": report.exhausted})

    # ----- step 2: enrichment waterfall -------------------------------------------
    def enrich(self, all_leads: list[Lead], budget: int, report: ListReport, only_scored: bool = False) -> None:
        """`only_scored`: look up only people already scored (or kept by the client); the others stay found,
        for when the Qualifier can't score them first (the AI account is out of credit)."""
        state = self.leads.state()
        spent = state.get("credits_spent", 0)
        todo = [lead for lead in all_leads if lead.status == "found" and not lead.email]
        skipped: set[str] = set()
        if only_scored:
            skipped = {lead.key for lead in todo if lead.fit_score is None}
            todo = [lead for lead in todo if lead.fit_score is not None]
        for enricher in self.enrichers:              # waterfall: each one only sees the misses so far
            todo = [lead for lead in todo if not lead.email]
            if not todo:
                break
            result = enricher.enrich(todo, max_credits=max(budget - spent, 0))
            spent += result.credits_spent
            report.credits_spent += result.credits_spent
            skipped |= result.skipped
            for lead in todo:
                if lead.key in result.people:         # the real name and profile, even without an email
                    lead.fill_identity(result.people[lead.key])
                if lead.key in result.emails:
                    lead.email, lead.email_source = result.emails[lead.key], enricher.name
                    lead.verification = result.verifications.get(lead.key, "")
                    skipped.discard(lead.key)
            if result.note:
                report.notes.append(f"{enricher.name}: {result.note}")
            self._emit("list.enriched", enricher=enricher.name, attempted=len(todo) - len(result.skipped),
                       found=len(result.emails), skipped=len(result.skipped), credits=result.credits_spent,
                       credits_total=spent, note=result.note)
        for lead in all_leads:
            if lead.status != "found":
                continue
            if not lead.email:
                if lead.key in skipped:      # some enricher could not try it yet (budget): next run
                    report.waiting += 1
                else:                        # every enricher tried and found nothing
                    lead.move("no_email")
                    report.no_email += 1
                continue
            email = lead.email.strip().lower()
            if not lead.company_domain:      # found from a profile link: the work email names the company
                domain = email.split("@")[-1]
                if domain in FREE_MAIL:
                    lead.reject("personal email address")
                    report.reject("personal email address")
                    continue
                lead.company_domain = domain
            if email in self.known_emails:
                lead.reject("duplicate email")
                report.reject("duplicate email")
                continue
            if reason := self.suppression.blocks(lead):
                lead.reject(reason)
                report.reject(reason)
                continue
            if self._rejected_by_client(lead):
                lead.reject("rejected by you")
                report.reject("rejected by you")
                continue
            self.known_emails.add(email)
            lead.email = email
            lead.move("enriched")
            report.enriched += 1
        report.credits_left = max(budget - spent, 0)
        self.leads.save_state({**self.leads.state(), "credits_spent": spent})

    # ----- step 3: verification ---------------------------------------------------
    def verify(self, all_leads: list[Lead], allow_catch_all: bool, report: ListReport) -> None:
        counts: dict[str, int] = {}
        todo = [lead for lead in all_leads if lead.status == "enriched"]
        if todo:
            activity.step("list_builder", "Verifying emails", total=len(todo), unit="emails")
        for i, lead in enumerate(todo):
            activity.progress(i)
            if lead.verification not in ("verified", "catch_all"):   # not already checked upstream
                if self.verifier is None:                # no email checker: keep it for LinkedIn, or wait
                    if self.unverified_ok:
                        lead.move("verified")
                        report.verified += 1
                    continue
                lead.verification = self.verifier.verify(lead.email)
            counts[lead.verification] = counts.get(lead.verification, 0) + 1
            if lead.verification == "verified" or (lead.verification == "catch_all" and allow_catch_all):
                lead.move("verified")
                report.verified += 1
            else:
                reason = f"email {lead.verification or 'unverified'}"
                lead.reject(reason)
                report.reject(reason)
        if counts:
            self._emit("list.verified", **counts)

    def run(self, filters: SearchFilters, brief: CampaignBrief, limit: int, enrich: bool = True,
            search: bool = True) -> ListReport:
        """Search, describe, score, then (with `enrich`) look up and verify emails. `enrich=False` is the
        segment check: it finds and scores a sample and pays for no email lookup. `search=False` only works
        on the people already found (an agent whose sourcing is off)."""
        report = ListReport()
        all_leads = self.leads.load()
        if search:
            self.search(filters, limit, all_leads, report)
        self.leads.save(all_leads)                       # checkpoint before spending credits
        fresh = [lead for lead in all_leads if lead.status == "found" and not lead.email and lead.fit_score is None]
        if fresh and self.companies is not None:        # company facts, so scoring has something to go on
            report.companies_described = self.companies.describe(fresh)
            self.leads.save(all_leads)
        if fresh and self.prequalify is not None:       # score first: only fits get a paid email lookup
            pre = self.prequalify(fresh)
            report.prequalified, report.prescored = pre.qualified, pre.assessed
            self.leads.save(all_leads)
        if not enrich:
            self._emit("list.scouted", **{k: v for k, v in report.__dict__.items()})
            return report
        self.enrich(all_leads, brief.max_enrichment_credits, report)
        self.leads.save(all_leads)
        self.verify(all_leads, brief.allow_catch_all, report)
        self.leads.save(all_leads)
        self._emit("list.run", **{k: v for k, v in report.__dict__.items()})
        return report
