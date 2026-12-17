"""Apollo.io adapter: People API Search (free, no emails) and bulk match (1 credit per match).

Bulk match finds a person by Apollo id (people from the search, and preview leads the app saved with their
id) or, for preview and seeded leads without one, by first name and company (domain and name; the last name
only when it is real, never a masked "We***s"). A match by first name alone is kept only when Apollo's
person has the same first name, works at the same company and, when both are known, holds a similar title.
A match also gives the person's real name, LinkedIn profile, photo (`photo_url`) and company logo
(`organization.logo_url`); the search gives the same two pictures when Apollo has them.

Parameter names match Apollo's People API Search. The REST paths in ENDPOINTS
could not be checked against the live docs from the build sandbox: run
`gtm doctor <client>` once with a real key to confirm them before the pilot.
"""

from __future__ import annotations

import re

from gtm.leads import Lead, masked, real_name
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
NAME_MATCH_SOURCES = ("preview",)   # leads without an Apollo id that bulk_match looks up by name and company
TITLE_WORDS = {"ceo": "chief executive officer", "cto": "chief technology officer", "cfo": "chief financial officer",
               "coo": "chief operating officer", "cmo": "chief marketing officer", "cro": "chief revenue officer",
               "cio": "chief information officer", "cpo": "chief product officer", "vp": "vice president",
               "svp": "senior vice president", "evp": "executive vice president", "md": "managing director",
               "gm": "general manager", "cofounder": "co founder", "founding": "founder", "owner": "owner founder"}
TITLE_STOP = {"of", "and", "the", "for", "at", "in", "to", "a", "an", "co", "head", "senior", "sr", "jr", "lead"}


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


def _words(text: str) -> set[str]:
    out = set()
    for w in re.findall(r"[a-z0-9]+", str(text or "").lower()):
        out.update(TITLE_WORDS.get(w, w).split())
    return {w[:-1] if len(w) > 3 and w.endswith("s") else w for w in out if w not in TITLE_STOP}


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def _same_person(lead: Lead, m: dict) -> bool:
    """Whether Apollo's match is this lead: the same first name at the same company, the same last name when
    the lead's is known, and with only a first name to go on, a title that shares a word with the lead's."""
    if _norm(m.get("first_name")) != _norm(lead.first_name):
        return False
    surname = real_name(lead.last_name)
    if surname and m.get("last_name") and not masked(m["last_name"]) and _norm(m["last_name"]) != _norm(surname):
        return False
    from gtm.providers.unipile import public_identifier
    pid = public_identifier(lead.linkedin_url).lower()
    if pid and public_identifier(m.get("linkedin_url") or "").lower() == pid:
        return True
    org = m.get("organization") or {}
    domain, company = _domain(org), _norm(org.get("name") or m.get("organization_name") or "")
    same_company = bool(lead.company_domain and domain == lead.company_domain) or bool(
        _norm(lead.company_name) and company and _norm(lead.company_name) == company)
    if not same_company:
        return False
    if not surname and lead.title and m.get("title"):
        return bool(_words(lead.title) & _words(m["title"]))
    return True


def name_detail(lead: Lead) -> dict:
    """bulk_match details for a lead without an Apollo id: never a masked last name."""
    d = {"first_name": lead.first_name}
    if real_name(lead.last_name):
        d["last_name"] = real_name(lead.last_name)
    if lead.company_domain:
        d["domain"] = lead.company_domain
    if lead.company_name:
        d["organization_name"] = lead.company_name
    if lead.linkedin_url:
        d["linkedin_url"] = lead.linkedin_url
    return d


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
        photo_url=p.get("photo_url") or "", company_logo_url=org.get("logo_url") or "",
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
        by_id = [lead for lead in leads if lead.source == "apollo" and lead.source_id]
        by_name = [lead for lead in leads if lead.source in NAME_MATCH_SOURCES and lead.first_name
                   and (lead.company_domain or lead.company_name or lead.linkedin_url)]
        batches = [("id", by_id[i:i + BULK_MATCH_MAX]) for i in range(0, len(by_id), BULK_MATCH_MAX)] + \
                  [("name", by_name[i:i + BULK_MATCH_MAX]) for i in range(0, len(by_name), BULK_MATCH_MAX)]
        for n, (kind, batch) in enumerate(batches):
            if result.credits_spent + len(batch) > max_credits:   # worst case: every one matches
                result.skipped.update(lead.key for _, rest in batches[n:] for lead in rest)
                break
            details = [{"id": lead.source_id} if kind == "id" else name_detail(lead) for lead in batch]
            data = self.api.request("POST", ENDPOINTS["bulk_match"], json={
                "details": details, "reveal_personal_emails": False, "reveal_phone_number": False,
            })
            matches = data.get("matches") or []
            result.credits_spent += sum(1 for m in matches if m)
            by_apollo_id = {m.get("id"): m for m in matches if m}
            for j, lead in enumerate(batch):
                if kind == "id":
                    m = by_apollo_id.get(lead.source_id) or {}
                else:                          # in the order asked, else any match that is plainly this person
                    order = [matches[j]] if len(matches) == len(batch) else [x for x in matches if x]
                    m = next((x for x in order if x and _same_person(lead, x)), None) or {}
                if not m:
                    continue
                who = {k: m.get(k) or "" for k in ("first_name", "last_name", "linkedin_url", "title", "photo_url")}
                who["company_logo_url"] = (m.get("organization") or {}).get("logo_url") or ""
                if any(who.values()):
                    result.people[lead.key] = who
                # Only work emails Apollo itself rates as verified; guesses bounce.
                if m.get("email") and m.get("email_status") in (None, "verified"):
                    result.emails[lead.key] = m["email"].strip().lower()
        return result
