import json

import httpx2 as httpx
from conftest import FakeLLM
from test_phase2 import C, FakeEnricher, FakeSender, FakeSource, FakeVerifier, person, store  # noqa: F401

from gtm.agents.qualifier import score
from gtm.pipeline import Pipeline, Providers
from gtm.providers.treg import TregClient
from gtm.providers.treg_company import TregCompanyData, company_facts, job_facts
from gtm.schemas import Assessments, LeadAssessment, ScoringCriterion


def _icp(campaign_icp):
    campaign_icp.scoring = [ScoringCriterion(criterion="Multi-entity", weight=60, how_to_check="site"),
                            ScoringCriterion(criterion="Hiring controller", weight=40, how_to_check="jobs")]
    return campaign_icp


def a(key, met=(), unknown=(), dq=""):
    return LeadAssessment(lead_key=key, score=0, criteria_met=list(met), criteria_unknown=list(unknown),
                          disqualifier_hit=dq, reason="r")


# ----------------------------------------------------------------------------- fairer score
def test_unknown_criteria_leave_the_base_but_half_the_weight_always_counts(campaign_icp):
    icp = _icp(campaign_icp)
    assert score(a("x", met=["Multi-entity", "Hiring controller"]), icp) == 100
    assert score(a("x", met=["Multi-entity"]), icp) == 60                         # controller known: unmet
    assert score(a("x", met=["Multi-entity"], unknown=["Hiring controller"]), icp) == 100
    assert score(a("x", met=["Hiring controller"], unknown=["Multi-entity"]), icp) == 80   # 40 / max(40, 50)
    assert score(a("x", unknown=["Multi-entity", "Hiring controller"]), icp) == 0


# ----------------------------------------------------------------------------- reading answers
def test_company_and_job_facts_read_varied_shapes():
    f = company_facts({"output": {"company": {"name": "Acme", "domain": "acme.com", "industry": "Software",
                                              "employee_count": 85, "country": "United States",
                                              "total_funding": {"amount": "12000000"}}}})
    assert f == {"company_domain": "acme.com", "industry": "Software", "employees": "85",
                 "hq_country": "United States", "funding": "12000000"}
    assert company_facts({"output": {"companies": [{"headcount": "51-200", "sector": "SaaS", "about": "CRM"}]}}) == \
        {"industry": "SaaS", "employees": "51-200", "description": "CRM"}
    j = job_facts({"output": {"jobs": [{"title": "Sales Development Representative"}, {"title": "Backend Engineer"},
                                       {"title": "Account Executive"}]}})
    assert j["open_jobs"] == "3" and j["open_sales_jobs"] == "2" and "Backend" in j["other_job_titles"]
    assert job_facts({"output": {}}) == {}


def test_describe_looks_each_company_up_once_and_fills_domains(tmp_path):
    seen = []

    def handler(request):
        body = json.loads(request.content)
        seen.append((request.url.path.split("/")[-1], body))
        if request.url.path.endswith("companies.enrich"):
            return httpx.Response(200, json={"output": {"domain": "acme.com", "industry": "SaaS", "employees": 40}},
                                  headers={"X-Treg-Cost-Micro": "900"})
        return httpx.Response(200, json={"output": {"jobs": [{"title": "SDR"}]}}, headers={"X-Treg-Cost-Micro": "0"})

    client = TregClient("tok", http=httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda s: None)
    data = TregCompanyData(client, tmp_path / "company_facts.json")
    leads = [person(1, ""), person(2, "")]
    for lead in leads:
        lead.company_name = "Acme"
    assert data.describe(leads) == 1                                  # one company, two people
    assert [s[0] for s in seen] == ["treg.companies.enrich", "treg.companies.jobs"]
    assert seen[0][1] == {"name": "Acme"} and seen[1][1] == {"domain": "acme.com"}
    assert all(lead.company_domain == "acme.com" and lead.company_info["open_sales_jobs"] == "1" for lead in leads)
    assert data.spent_micro == 900
    again = [person(3, "")]
    again[0].company_name = "Acme"
    assert data.describe(again) == 0 and len(seen) == 2              # cached
    assert again[0].company_info["industry"] == "SaaS"


# ----------------------------------------------------------------------------- score first
class FakeCompanies:
    spent_micro = 0

    def __init__(self):
        self.calls = []

    def describe(self, leads):
        self.calls.append([lead.key for lead in leads])
        for lead in leads:
            lead.company_info = {**lead.company_info, "employees": "250"}   # inside the 201-500 target
        return len(leads)


def test_only_leads_that_fit_get_an_email_lookup(store, settings, campaign_icp):
    leads = [person(1, "acme.com"), person(2, "hooli.com"), person(3, "initech.com")]
    llm = FakeLLM({"Assessments": [Assessments(assessments=[
        a("apollo:1", met=["Multi-entity", "Hiring controller"]),
        a("apollo:2", met=["Hiring controller"]),                       # 40 < 60
        a("apollo:3", dq="Competitor")])]})
    enricher = FakeEnricher({"apollo:1": "pat@acme.com", "apollo:2": "pat@hooli.com"})
    companies = FakeCompanies()
    p = Pipeline(store, llm, settings, providers=Providers(
        source=FakeSource([leads]), enrichers=[enricher], verifier=FakeVerifier({}), sender=FakeSender(),
        companies=companies))
    r = p.build_list(C, limit=10)
    assert companies.calls and enricher.calls == [["apollo:1"]]       # no paid lookup for the misfits
    assert (r.prescored, r.prequalified, r.verified) == (3, 1, 1)
    q = p.qualify(C)                                                  # already scored: no second Claude call
    assert (q.assessed, q.qualified) == (1, 1) and len(llm.calls) == 1
    status = {lead.key: lead.status for lead in p.lead_store(C).load()}
    assert status == {"apollo:1": "qualified", "apollo:2": "rejected", "apollo:3": "rejected"}
