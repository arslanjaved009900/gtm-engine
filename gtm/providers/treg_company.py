"""Company facts for leads whose source gives only a name: Treg's routed company lookups.

Treg's people search returns a person, a title and a company name. The Qualifier scores a
lead on company facts (size, industry, location, funding, hiring), so without them every
lead scores zero. This fills `lead.company_info` before scoring:

- treg.companies.enrich: firmographics from a domain or a company name (about $0.001 a hit)
- treg.companies.jobs:   open job postings, the hiring signal (free to a few cents a hit)

Answers are cached per company in the client's folder, so a company is looked up once
across campaigns and runs. Treg's routed answers vary by provider, so fields are read
leniently: known names first, then any short scalar values.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from gtm import activity
from gtm.leads import Lead, now
from gtm.listbuilder import company_key
from gtm.providers.treg import MICRO, TregClient

log = logging.getLogger(__name__)

ENRICH = "treg.companies.enrich"
JOBS = "treg.companies.jobs"

# (field shown to the Qualifier, names providers use for it)
FIELDS: list[tuple[str, tuple[str, ...]]] = [
    ("company_domain", ("domain", "website", "website_url", "primary_domain", "company_domain")),
    ("industry", ("industry", "industries", "primary_industry", "category", "sector")),
    ("employees", ("employee_count", "employees", "estimated_num_employees", "headcount", "size",
                   "employee_range", "company_size", "staff_count")),
    ("founded", ("founded", "founded_year", "year_founded")),
    ("hq_country", ("country", "hq_country", "headquarters_country", "country_code")),
    ("hq_location", ("location", "headquarters", "hq", "hq_location", "city", "address")),
    ("revenue", ("revenue", "annual_revenue", "revenue_range", "estimated_revenue")),
    ("funding", ("total_funding", "funding", "funding_total", "total_funding_usd", "latest_funding_stage",
                 "last_funding_type", "funding_stage", "last_funding_round")),
    ("description", ("description", "short_description", "about", "summary", "tagline", "seo_description")),
    ("keywords", ("keywords", "tags", "specialties", "technologies", "tech_stack")),
    ("company_linkedin", ("linkedin_url", "linkedin", "linkedin_company_url")),
]
SALES_DEV = re.compile(r"\b(sdr|bdr|sales development|business development rep|account executive|"
                       r"inside sales|outbound|lead gen|appointment setter|head of sales|vp sales|sales)\b", re.I)


def _flat(v) -> str:
    if v is None or v == "" or v == [] or v == {}:
        return ""
    if isinstance(v, list):
        return ", ".join(_flat(x) for x in v[:8] if _flat(x))[:300]
    if isinstance(v, dict):
        for k in ("name", "value", "label", "amount", "text", "city", "country"):
            if v.get(k):
                return _flat(v[k])
        return ", ".join(f"{k}: {_flat(x)}" for k, x in list(v.items())[:4] if _flat(x))[:300]
    return str(v).strip()[:400]


def _record(body: dict) -> dict:
    """The company object inside a routed answer: output, output.company, or output.companies[0]."""
    out = body.get("output", body)
    if isinstance(out, dict):
        for k in ("company", "organization", "data", "result"):
            if isinstance(out.get(k), dict):
                return out[k]
        for k in ("companies", "results", "items"):
            if isinstance(out.get(k), list) and out[k] and isinstance(out[k][0], dict):
                return out[k][0]
        return out
    if isinstance(out, list) and out and isinstance(out[0], dict):
        return out[0]
    return {}


def company_facts(body: dict) -> dict[str, str]:
    rec = _record(body)
    facts: dict[str, str] = {}
    for name, keys in FIELDS:
        for k in keys:
            if k in rec and _flat(rec[k]):
                facts[name] = _flat(rec[k])
                break
    if len(facts) < 3:                       # unknown shape: keep a few short scalar fields as they are
        for k, v in rec.items():
            if k.startswith("_") or k in facts or len(facts) >= 12:
                continue
            if isinstance(v, (str, int, float)) and str(v).strip() and len(str(v)) <= 200:
                facts[k] = str(v).strip()
    return facts


def job_facts(body: dict) -> dict[str, str]:
    out = body.get("output", body)
    jobs = None
    if isinstance(out, dict):
        for k in ("jobs", "postings", "results", "items", "data"):
            if isinstance(out.get(k), list):
                jobs = out[k]
                break
    elif isinstance(out, list):
        jobs = out
    if jobs is None:
        return {}
    titles = [_flat(j.get("title") or j.get("name") or j.get("job_title")) if isinstance(j, dict) else _flat(j)
              for j in jobs]
    titles = [t for t in titles if t]
    sales = [t for t in titles if SALES_DEV.search(t)]
    return {
        "open_jobs": str(len(titles)),
        "open_sales_jobs": str(len(sales)),
        "sales_job_titles": "; ".join(sales[:6]),
        "other_job_titles": "; ".join([t for t in titles if t not in sales][:6]),
    }


def _domain(raw: str) -> str:
    d = raw.strip().lower().removeprefix("https://").removeprefix("http://").removeprefix("www.").split("/")[0]
    return d if "." in d and " " not in d else ""


class TregCompanyData:
    name = "treg"

    def __init__(self, client: TregClient, cache_file: Path, *, jobs: bool = True,
                 max_enrich_usd: float = 0.02, max_jobs_usd: float = 0.03):
        self.client, self.cache_file, self.jobs = client, cache_file, jobs
        self.max_enrich, self.max_jobs = int(max_enrich_usd * MICRO), int(max_jobs_usd * MICRO)
        self.spent_micro = 0
        self.stop_at: float | None = None

    def _load(self) -> dict:
        try:
            return json.loads(self.cache_file.read_text()) if self.cache_file.exists() else {}
        except ValueError:
            return {}

    def _save(self, cache: dict) -> None:
        self.cache_file.parent.mkdir(parents=True, exist_ok=True)
        self.cache_file.write_text(json.dumps(cache, indent=1))

    def _ask(self, endpoint: str, body: dict, max_cost: int) -> dict:
        answer = self.client.call(endpoint, body, max_cost_micro=max_cost)
        self.spent_micro += answer.cost_micro
        if answer.status >= 400 or answer.status == 202:
            return {}
        return answer.body

    def describe(self, leads: list[Lead]) -> int:
        """Fill company_info on every lead from cached or fresh lookups. Returns companies looked up."""
        import time
        cache = self._load()
        groups: dict[str, list[Lead]] = {}
        for lead in leads:
            k = company_key(lead)
            if k:
                groups.setdefault(k, []).append(lead)
        todo = [k for k in groups if k not in cache]
        activity.step("list_builder", "Looking up company facts (Treg)", total=len(todo), unit="companies")
        looked = 0
        for i, k in enumerate(todo):
            activity.progress(i)
            if self.stop_at is not None and time.monotonic() >= self.stop_at:
                break
            lead = groups[k][0]
            ident = {"domain": lead.company_domain} if lead.company_domain else {"name": lead.company_name}
            facts = company_facts(self._ask(ENRICH, ident, self.max_enrich))
            domain = lead.company_domain or _domain(facts.get("company_domain", ""))
            if self.jobs and domain:
                facts.update(job_facts(self._ask(JOBS, {"domain": domain}, self.max_jobs)))
            cache[k] = {**facts, "_at": now()}
            looked += 1
            if looked % 10 == 0:
                self._save(cache)
        self._save(cache)
        for k, group in groups.items():
            facts = {f: v for f, v in (cache.get(k) or {}).items() if not f.startswith("_")}
            found = _domain(facts.pop("company_domain", ""))
            for lead in group:
                if not lead.company_domain and found:
                    lead.company_domain = found       # lets the email finder use name + domain
                lead.company_info = {**lead.company_info, **facts}
        return looked
