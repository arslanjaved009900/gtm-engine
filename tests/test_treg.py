import json

import httpx2 as httpx
import pytest
from test_phase2 import C, FakeEnricher, FakeSource, FakeVerifier, person, store  # noqa: F401

from gtm.pipeline import Pipeline, Providers
from gtm.providers.base import ProviderError
from gtm.providers.treg import EMAIL_FIND, MICRO, TregBudget, TregClient, TregEnricher, find_body

from test_phase2 import FakeSender


def budget(tmp_path, per_1000=10.0, per_lead=0.25):
    return TregBudget(tmp_path / "treg_ledger.json", per_1000, per_lead)


def treg(handler, b, account="northwind"):
    http = httpx.Client(transport=httpx.MockTransport(handler))
    return TregEnricher(TregClient("tok", http=http, sleep=lambda s: None), b, account=account)


def answer(email="", verdict="valid", cost=0, status=200):
    body = {"output": {"email": email}, "_treg": {"served_by": "x", "charged_micro": cost,
                                                  "verification": {"verdict": verdict}}}
    return httpx.Response(status, json=body, headers={"X-Treg-Cost-Micro": str(cost)})


# ----------------------------------------------------------------------------- the average rule
def test_allowance_starts_at_one_cent_and_banks_savings(tmp_path):
    b = budget(tmp_path)
    assert b.allowance_micro() == 10_000                     # $10 / 1,000 = 1 cent for the first lead
    for _ in range(1000):                                    # the user's example: 1,000 leads at $5
        b.record(cost_micro=5_000, found=True, client="a")
    # $10.01 allowed in total for 1,001 leads, $5 spent: up to $5.01 may go on the next one,
    # but no single lookup may exceed the per-lead ceiling.
    assert b.allowance_micro() == int(0.25 * MICRO)
    assert budget(tmp_path, per_lead=10).allowance_micro() == 5_010_000


def test_average_never_exceeds_target_when_spending_full_allowance(tmp_path):
    b = budget(tmp_path)
    for i in range(500):
        b.record(cost_micro=2_000 if i < 200 else b.allowance_micro(), found=True, client="a")
        s = b.load()
        assert s["spent_micro"] / s["leads"] <= 10_000      # never above 1 cent a lead on average


def test_misses_cost_count_against_the_average(tmp_path):
    b = budget(tmp_path)
    b.record(cost_micro=8_000, found=False, client="a")       # paid, found nothing
    assert b.allowance_micro() == 2_000
    assert "0 leads" in b.summary()


# ----------------------------------------------------------------------------- the client
def test_sends_allowance_as_hard_ceiling_and_reads_cost(tmp_path):
    seen = []

    def handler(request):
        seen.append(request)
        return answer("Pat@Co1.com", cost=3_500)

    b = budget(tmp_path)
    result = treg(handler, b).enrich([person(1, "co1.com")], max_credits=0)
    req = seen[0]
    assert req.url.path == f"/call/{EMAIL_FIND}"
    assert req.headers["X-Treg-Token"] == "tok"
    assert req.headers["X-Treg-Route-Max-Cost"] == "0.010000"
    assert req.headers["X-Treg-Route-Verify"] == "strict"
    assert json.loads(req.content) == {"domain": "co1.com", "first_name": "Pat", "last_name": "Lee"}
    assert result.emails == {"apollo:1": "pat@co1.com"} and result.verifications == {"apollo:1": "verified"}
    s = b.load()
    assert (s["spent_micro"], s["leads"], s["by_client"]["northwind"]["leads"]) == (3_500, 1, 1)


def test_route_max_cost_refusal_is_skipped_and_free(tmp_path):
    b = budget(tmp_path)
    r = treg(lambda req: httpx.Response(402, json={"detail": {"error": "route_max_cost"}}), b).enrich(
        [person(1, "co1.com")], max_credits=0)
    assert r.skipped == {"apollo:1"} and not r.emails
    assert not b.path.exists()                               # nothing recorded: uncharged


def test_insufficient_balance_stops_further_calls(tmp_path):
    calls = []

    def handler(req):
        calls.append(req)
        return httpx.Response(402, json={"detail": {"error": "insufficient_balance"}})

    r = treg(handler, budget(tmp_path)).enrich([person(1, "co1.com"), person(2, "co2.com")], max_credits=0)
    assert len(calls) == 1 and r.skipped == {"apollo:1", "apollo:2"} and r.note == "insufficient_balance"


def test_no_calls_once_allowance_is_spent(tmp_path):
    b = budget(tmp_path)
    b.record(cost_micro=10_000, found=False, client="a")      # a costly miss used the cent
    calls = []
    r = treg(lambda req: calls.append(req) or answer(), b).enrich([person(1, "co1.com")], max_credits=0)
    assert not calls and r.skipped == {"apollo:1"} and r.note == "average-cost rule"


def test_unverified_verdicts_are_not_trusted_and_errors_raise(tmp_path):
    b = budget(tmp_path)
    r = treg(lambda req: answer("a@co1.com", verdict="unknown", cost=100), b).enrich([person(1, "co1.com")], 0)
    assert r.emails and not r.verifications                  # Instantly verifies it later
    with pytest.raises(ProviderError):
        treg(lambda req: httpx.Response(400, json={"detail": "bad"}), b).enrich([person(2, "co2.com")], 0)


def test_retries_capacity_errors(tmp_path):
    replies = [httpx.Response(503, headers={"retry-after": "1"}), answer("a@co1.com", cost=100)]
    r = treg(lambda req: replies.pop(0), budget(tmp_path)).enrich([person(1, "co1.com")], 0)
    assert r.emails == {"apollo:1": "a@co1.com"}


def test_find_body_uses_linkedin_when_last_name_is_masked():
    lead = person(1, "co1.com")
    lead.last_name = "L***"
    assert find_body(lead) is None
    lead.linkedin_url = "https://linkedin.com/in/pat"
    assert find_body(lead) == {"domain": "co1.com", "linkedin_url": "https://linkedin.com/in/pat"}


# ----------------------------------------------------------------------------- in the waterfall
def test_treg_fills_apollo_misses_and_skips_reverification(store, settings, tmp_path):  # noqa: F811
    pages = [[person(i, f"co{i}.com") for i in range(1, 4)]]
    apollo = FakeEnricher({"apollo:1": "p@co1.com"})

    def handler(req):
        domain = json.loads(req.content)["domain"]
        if domain == "co2.com":
            return answer("p@co2.com", cost=4_000)
        if domain == "co3.com":
            return httpx.Response(402, json={"detail": {"error": "route_max_cost"}})
        raise AssertionError("Treg must only see Apollo's misses")

    b = budget(tmp_path)
    verified_by_instantly = []

    class Verifier(FakeVerifier):
        def verify(self, email):
            verified_by_instantly.append(email)
            return "verified"

    p = Pipeline(store, None, settings, providers=Providers(
        source=FakeSource(pages), enrichers=[apollo, treg(handler, b)], verifier=Verifier({}), sender=FakeSender()))
    r = p.build_list(C, limit=3)
    leads = {lead.key: lead for lead in p.lead_store(C).load()}
    assert leads["apollo:2"].status == "verified" and leads["apollo:2"].email_source == "treg"
    assert leads["apollo:3"].status == "found"               # no provider fit the allowance: retried later
    assert r.waiting == 1
    assert verified_by_instantly == ["p@co1.com"]            # Treg's strict verdict was enough
    assert b.load()["leads"] == 1


def test_stops_looking_up_emails_at_the_run_deadline(tmp_path):
    calls = []

    def handler(request):
        calls.append(request)
        return answer("ann@acme.com", cost=1_000)

    t = treg(handler, budget(tmp_path))
    t.stop_at = 0.0                                          # the run's time is already up
    leads = [person(i, f"acme{i}.com") for i in range(3)]
    r = t.enrich(leads, max_credits=100)
    assert calls == [] and r.skipped == {lead.key for lead in leads}   # left for the next run
