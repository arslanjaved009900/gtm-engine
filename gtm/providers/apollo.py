"""Apollo.io adapter: People API Search (free, no emails) and bulk match (1 credit per match).

Parameter names match Apollo's People API Search. The REST paths in ENDPOINTS
could not be checked against the live docs from the build sandbox: run
`gtm doctor <client>` once with a real key to confirm them before the pilot.
"""

from __future__ import annotations

import re

from gtm.leads import Lead
from gtm.providers.base import EnrichResult, SearchPage
from gtm.providers.http import JsonClient
from gtm.schemas import SearchFilters

BASE_URL = "https://api.apollo.io"
ENDPOINTS = {
    "search": "/api/v1/mixed_people/api_search",
    "bulk_match": "/api/v1/people/bulk_match",
}
PER_PAGE = 100          # Apollo's maximum
BULK_MATCH_MAX = 10     # people per bulk_match call


def employee_range(text: str) -> str | None:
    """'201-500' -> '201,500'; '1000+' -> '1000,1000000'; anything else -> None."""
    nums = [int(n) for n in re.findall(r"\d+", text.replace(",", ""))]
    if len(nums) >= 2:
        return f"{nums[0]},{nums[1]}"
    if len(nums) == 1 and "+" in text:
        return f"{nums[0]},1000000"
    return None


def search_params(f: SearchFilters, page: int) -> dict:
    params: dict = {"page": page, "per_page": PER_PAGE}
    if f.person_titles:
        params["person_titles"] = f.person_titles
    if f.person_seniorities:
        params["person_seniorities"] = [s.lower().replace(" ", "_") for s in f.person_seniorities]
    if f.locations:
        params["person_locations"] = f.locations
    ranges = [r for r in (employee_range(x) for x in f.employee_ranges) if r]
    if ranges:
        params["organization_num_employees_ranges"] = ranges
    if f.industries_or_keywords:
        params["q_organization_keyword_tags"] = f.industries_or_keywords
    if f.technologies:
        params["currently_using_any_of_technology_uids"] = [
            re.sub(r"[ .]+", "_", t.strip().lower()) for t in f.technologies]
    if f.job_posting_keywords:
        params["q_organization_job_titles"] = f.job_posting_keywords
    return params


def _domain(org: dict) -> str:
    raw = org.get("primary_domain") or org.get("website_url") or ""
    return re.sub(r"^(https?://)?(www\.)?", "", raw).split("/")[0].lower()


def person_to_lead(p: dict) -> Lead:
    org = p.get("organization") or {}
    info = {k: str(org[k]) for k in ("industry", "estimated_num_employees", "founded_year",
                                     "annual_revenue_printed", "short_description") if org.get(k)}
    location = ", ".join(x for x in (p.get("city"), p.get("state"), p.get("country")) if x)
    return Lead(
        key=f"apollo:{p['id']}", source="apollo", source_id=p["id"],
        first_name=p.get("first_name") or "",
        last_name=p.get("last_name") or p.get("last_name_obfuscated") or "",
        title=p.get("title") or "", seniority=p.get("seniority") or "",
        linkedin_url=p.get("linkedin_url") or "", location=location,
        company_name=org.get("name") or p.get("organization_name") or "",
        company_domain=_domain(org), company_info=info,
        email=p.get("email") or "", email_source="apollo" if p.get("email") else "",
    )


class Apollo:
    name = "apollo"

    def __init__(self, api_key: str, client: JsonClient | None = None):
        self.api = client or JsonClient(BASE_URL, {"x-api-key": api_key, "Cache-Control": "no-cache"},
                                        vendor="Apollo")

    def search(self, filters: SearchFilters, page: int) -> SearchPage:
        data = self.api.request("POST", ENDPOINTS["search"], json=search_params(filters, page))
        people = data.get("people") or []
        total = int(data.get("total_entries") or (data.get("pagination") or {}).get("total_entries") or 0)
        return SearchPage(leads=[person_to_lead(p) for p in people if p.get("id")], total=total,
                          page=page, has_more=len(people) == PER_PAGE and page * PER_PAGE < max(total, 1))

    def enrich(self, leads: list[Lead], max_credits: int) -> EnrichResult:
        result = EnrichResult()
        todo = [lead for lead in leads if lead.source == "apollo"]
        for i in range(0, len(todo), BULK_MATCH_MAX):
            batch = todo[i:i + BULK_MATCH_MAX]
            if result.credits_spent + len(batch) > max_credits:   # worst case: every one matches
                result.skipped.update(lead.key for lead in todo[i:])
                break
            data = self.api.request("POST", ENDPOINTS["bulk_match"], json={
                "details": [{"id": lead.source_id} for lead in batch],
                "reveal_personal_emails": False, "reveal_phone_number": False,
            })
            matches = data.get("matches") or []
            by_id = {m.get("id"): m for m in matches if m}
            result.credits_spent += len(by_id)
            for lead in batch:
                m = by_id.get(lead.source_id) or {}
                # Only work emails Apollo itself rates as verified; guesses bounce.
                if m.get("email") and m.get("email_status") in (None, "verified"):
                    result.emails[lead.key] = m["email"].strip().lower()
        return result
