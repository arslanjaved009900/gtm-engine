"""Treg people search (`treg.people.search`): the List Builder's people source when the client has
no Apollo key, or when GTM_PEOPLE_SOURCE=treg.

Treg routes the search across many data providers, cheapest first, and bills per row found, so a
page is capped twice: `limit` rows per call and an X-Treg-Route-Max-Cost ceiling per call
(GTM_TREG_SEARCH_MAX_COST, default $0.50). Emails still come from the enrichment waterfall
(treg.people.email.find) and are verified before anyone is emailed.

Each (location, job title) pair is its own search, since many providers return a single page.
Treg pages with a cursor, not page numbers. The List Builder counts pages, so the cursor for each
page is kept in a small file per client (keyed by the search filters) and survives between runs.
Rows come from many providers with different field names; `row_to_lead` reads the common ones and
drops rows without a name or a company domain (the List Builder would reject them anyway).
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from pathlib import Path

from gtm.leads import Lead
from gtm.providers.base import ProviderError, SearchPage
from gtm.providers.treg import MICRO, TregClient
from gtm.schemas import SearchFilters

log = logging.getLogger(__name__)

PEOPLE_SEARCH = "treg.people.search"
PER_PAGE = 50

COUNTRY_CODES = {
    "united states": "US", "usa": "US", "us": "US", "united states of america": "US", "america": "US",
    "united kingdom": "GB", "uk": "GB", "great britain": "GB", "england": "GB", "france": "FR",
    "germany": "DE", "canada": "CA", "australia": "AU", "ireland": "IE", "netherlands": "NL",
    "spain": "ES", "italy": "IT", "sweden": "SE", "denmark": "DK", "norway": "NO", "belgium": "BE",
    "switzerland": "CH", "united arab emirates": "AE", "uae": "AE", "india": "IN", "singapore": "SG",
    "new zealand": "NZ", "pakistan": "PK", "portugal": "PT", "poland": "PL", "austria": "AT",
}


def _clean_domain(raw: str) -> str:
    return re.sub(r"^(https?://)?(www\.)?", "", (raw or "").strip().lower()).split("/")[0]


def _get(row: dict, *keys: str) -> str:
    for k in keys:
        v = row.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def search_units(f: SearchFilters) -> list[tuple[str, str]]:
    """(location, title) pairs. Many providers return one page with no cursor, so searching each
    title in each location separately is what reaches more than a few dozen people."""
    return [(loc, title) for loc in (f.locations or [""]) for title in (f.person_titles or [""])]


def search_body(f: SearchFilters, location: str, title: str = "") -> dict:
    """One routed search per location and title: the title as the identity, the rest in words."""
    words = []
    if f.person_seniorities:
        words.append(" or ".join(s.replace("_", " ") for s in f.person_seniorities[:4]))
    if f.industries_or_keywords:
        words.append("at " + " or ".join(f.industries_or_keywords[:4]) + " companies")
    if f.employee_ranges:
        words.append("with " + " or ".join(f.employee_ranges[:4]) + " employees")
    if f.job_posting_keywords:
        words.append("currently hiring " + " or ".join(f.job_posting_keywords[:3]))
    body: dict = {"limit": PER_PAGE}
    titles = [title] if title else f.person_titles[:10]
    if titles:
        body["title"] = titles if len(titles) > 1 else titles[0]
    if words:
        body["q"] = " ".join([" or ".join(titles[:3]) if titles else "decision makers", *words])
    if location:
        code = COUNTRY_CODES.get(location.strip().lower())
        if code:
            body["country"] = code
        else:
            body["location"] = location
    if f.industries_or_keywords:
        body["keywords"] = f.industries_or_keywords[:6]
    return body


def row_to_lead(row: dict) -> Lead | None:
    """One provider row -> a lead. A row needs a first name and either the company's domain or a
    profile link: many people-search providers give the company by name only, and the Treg email
    finder works from the profile link; the domain then comes from the email found."""
    company = row.get("company") if isinstance(row.get("company"), dict) else {}
    company_name = row["company"].strip() if isinstance(row.get("company"), str) else ""
    domain = _clean_domain(_get(row, "company_domain", "domain", "company_website", "website", "organization_domain")
                           or _get(company, "domain", "website", "website_url"))
    first, last = _get(row, "first_name", "firstName"), _get(row, "last_name", "lastName")
    full = _get(row, "full_name", "name", "fullName")
    if full and not first:
        first, _, last = full.partition(" ")
    link = _get(row, "linkedin_url", "linkedin", "profile_url", "linkedinUrl", "url")
    linkedin = link if "linkedin.com/" in link.lower() else ""
    if not first or not (domain or linkedin):
        return None
    ident = _get(row, "id", "person_id") or linkedin or f"{first} {last}@{domain}"
    sid = hashlib.sha1(ident.lower().encode()).hexdigest()[:16]
    location = row.get("location")
    location = location if isinstance(location, str) else ", ".join(
        str(v) for v in (location or {}).values() if isinstance(v, str)) if isinstance(location, dict) else ""
    info = {k: v for k, v in {
        "industry": _get(row, "industry", "company_industry") or _get(company, "industry"),
        "estimated_num_employees": str(row.get("company_size") or company.get("size")
                                       or company.get("employee_count") or ""),
        "summary": _get(row, "summary", "headline")[:500],
        "title_since": _get(row, "title_since"),
    }.items() if v}
    return Lead(key=f"treg:{sid}", source="treg", source_id=sid, first_name=first.title() if first.islower() else first,
                last_name=last, title=_get(row, "title", "job_title", "headline")[:200],
                company_name=_get(row, "company_name", "organization", "employer") or _get(company, "name")
                or company_name or domain,
                company_domain=domain, linkedin_url=linkedin, location=location[:200], company_info=info)


class TregPeopleSource:
    """PeopleSource over treg.people.search. Pages run location by location, each by cursor."""
    name = "treg"

    def __init__(self, client: TregClient, cursor_file: Path, max_cost_usd: float = 0.5):
        self.client, self.cursor_file = client, cursor_file
        self.max_cost_micro = int(max_cost_usd * MICRO)
        self.spent_micro = 0

    def _key(self, f: SearchFilters) -> str:
        return hashlib.sha1(f.model_dump_json().encode()).hexdigest()[:16]

    def _load(self) -> dict:
        return json.loads(self.cursor_file.read_text()) if self.cursor_file.exists() else {}

    def _save(self, data: dict) -> None:
        self.cursor_file.parent.mkdir(parents=True, exist_ok=True)
        self.cursor_file.write_text(json.dumps(data, indent=2))

    def search(self, filters: SearchFilters, page: int) -> SearchPage:
        units = search_units(filters)
        store = self._load()
        st = store.setdefault(self._key(filters), {"location": 0, "cursor": None, "pages": 0})
        if st["location"] >= len(units):
            return SearchPage(leads=[], total=0, page=page, has_more=False)
        body = search_body(filters, *units[st["location"]])
        if st["cursor"]:
            body["cursor"] = st["cursor"]
        answer = self.client.call(PEOPLE_SEARCH, body, max_cost_micro=self.max_cost_micro)
        self.spent_micro += answer.cost_micro
        if answer.status == 402:
            raise ProviderError("Treg balance is empty or the search cost cap was reached (402).")
        if answer.status >= 400:
            raise ProviderError(f"Treg people search -> {answer.status}: {str(answer.body)[:300]}")
        out = answer.body.get("output") or {}
        rows = out.get("people") if isinstance(out, dict) else out
        rows = rows if isinstance(rows, list) else []
        leads = [lead for lead in (row_to_lead(r) for r in rows if isinstance(r, dict)) if lead]
        if rows and not leads:
            log.warning("Treg rows had no usable name+domain; fields seen: %s", sorted(rows[0].keys())[:20])
        nxt = out.get("next_cursor") if isinstance(out, dict) else None
        if nxt and rows:
            st["cursor"] = nxt
        else:                                     # this location and title are done: next pair
            st["location"], st["cursor"] = st["location"] + 1, None
        st["pages"] += 1
        self._save(store)
        return SearchPage(leads=leads, total=len(rows), page=page, has_more=st["location"] < len(units))
