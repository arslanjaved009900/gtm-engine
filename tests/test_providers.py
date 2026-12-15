import json

import httpx2 as httpx
import pytest

from gtm.events import SupabaseEventLog
from gtm.providers.apollo import Apollo, employee_range, search_params
from gtm.providers.base import ProviderError
from gtm.providers.http import JsonClient
from gtm.providers.instantly import Instantly, parse_verification
from gtm.schemas import SearchFilters


def client(base, handler, vendor="X"):
    return JsonClient(base, {"k": "v"}, vendor=vendor, http=httpx.Client(transport=httpx.MockTransport(handler)),
                      sleep=lambda s: None)


def filters(**kw):
    base = dict(person_titles=["CFO"], person_seniorities=["C Suite"], industries_or_keywords=["SaaS"],
                employee_ranges=["201-500", "1,001-5,000", "10000+"], locations=["United States"],
                technologies=["NetSuite", "Google Analytics"], job_posting_keywords=["controller"],
                exclude_keywords=[])
    base.update(kw)
    return SearchFilters(**base)


def test_employee_range_and_search_params():
    assert employee_range("201-500") == "201,500"
    assert employee_range("1,001-5,000") == "1001,5000"
    assert employee_range("10000+") == "10000,1000000"
    assert employee_range("enterprise") is None
    p = search_params(filters(), page=3)
    assert p["organization_num_employees_ranges"] == ["201,500", "1001,5000", "10000,1000000"]
    assert p["person_seniorities"] == ["c_suite"]
    assert p["currently_using_any_of_technology_uids"] == ["netsuite", "google_analytics"]
    assert p["q_organization_job_titles"] == ["controller"] and p["page"] == 3 and p["per_page"] == 100


def test_apollo_search_and_bulk_match():
    sent = []

    def handler(req):
        body = json.loads(req.content)
        sent.append((req.url.path, body))
        if req.url.path.endswith("api_search"):
            return httpx.Response(200, json={"total_entries": 2, "people": [
                {"id": "a1", "first_name": "Pat", "last_name_obfuscated": "L***", "title": "CFO",
                 "organization": {"name": "Acme", "primary_domain": "acme.com", "industry": "software"}},
                {"id": "a2", "first_name": "Sam", "organization": {"name": "Hooli",
                                                                    "website_url": "https://www.hooli.com/"}}]})
        return httpx.Response(200, json={"matches": [
            {"id": "a1", "email": "Pat@Acme.com", "email_status": "verified"},
            {"id": "a2", "email": "sam@hooli.com", "email_status": "guessed"}]})

    a = Apollo("key", client=client("https://api.apollo.io", handler))
    page = a.search(filters(), 1)
    assert [lead.company_domain for lead in page.leads] == ["acme.com", "hooli.com"]
    assert page.leads[0].last_name == "L***" and page.leads[0].company_info == {"industry": "software"}
    assert not page.has_more
    r = a.enrich(page.leads, max_credits=10)
    assert r.emails == {"apollo:a1": "pat@acme.com"}          # guessed email is not trusted
    assert r.credits_spent == 2
    assert sent[1] == ("/api/v1/people/bulk_match", {"details": [{"id": "a1"}, {"id": "a2"}],
                                                     "reveal_personal_emails": False,
                                                     "reveal_phone_number": False})
    assert a.enrich(page.leads, max_credits=1).credits_spent == 0   # a batch that could exceed the cap is skipped


def test_http_retries_rate_limits_then_raises():
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(429, headers={"retry-after": "1"}) if len(calls) < 3 else httpx.Response(200, json={"ok": 1})

    assert client("https://x", handler).request("GET", "/a") == {"ok": 1}
    with pytest.raises(ProviderError, match="401"):
        client("https://x", lambda r: httpx.Response(401, text="bad key")).request("GET", "/a")


def test_instantly_verification_accounts_and_leads():
    seen = []

    def handler(req):
        seen.append((req.method, req.url.path, dict(req.url.params), json.loads(req.content) if req.content else None))
        path = req.url.path
        if path == "/api/v2/email-verification":
            return httpx.Response(200, json={"verification_status": "pending"})
        if path.startswith("/api/v2/email-verification/"):
            return httpx.Response(200, json={"verification_status": "verified", "catch_all": False})
        if path == "/api/v2/accounts":
            if "starting_after" not in req.url.params:
                return httpx.Response(200, json={"items": [{"email": "A@x.com", "status": 1, "stat_warmup_score": 97}],
                                                 "next_starting_after": "c1"})
            return httpx.Response(200, json={"items": [{"email": "b@x.com", "status": 2}]})
        if path == "/api/v2/leads/add":
            return httpx.Response(200, json={"leads_uploaded": len(json.loads(req.content)["leads"])})
        return httpx.Response(404)

    i = Instantly("key", client=client("https://api.instantly.ai/api/v2", handler), sleep=lambda s: None)
    assert i.verify("p@acme.com") == "verified"
    accts = i.list_accounts()
    assert [(a.email, a.active, a.warmup_score) for a in accts] == [("a@x.com", True, 97), ("b@x.com", False, None)]
    totals = i.add_leads("cmp", [{"email": f"{n}@x.com"} for n in range(250)])
    assert totals == {"leads_uploaded": 250}
    uploads = [s for s in seen if s[1] == "/api/v2/leads/add"]
    assert [len(s[3]["leads"]) for s in uploads] == [100, 100, 50]
    assert uploads[0][3]["skip_if_in_workspace"] is True


@pytest.mark.parametrize("data,expected", [
    ({"verification_status": "verified"}, "verified"),
    ({"verification_status": "verified", "catch_all": True}, "catch_all"),
    ({"verification_status": "invalid"}, "invalid"),
    ({"verification_status": "something-new"}, "unknown"),
])
def test_parse_verification(data, expected):
    assert parse_verification(data) == expected


def test_supabase_event_log_posts_and_never_raises():
    sent = []

    def ok(req):
        sent.append((req.url.path, req.headers["apikey"], json.loads(req.content)))
        return httpx.Response(201)

    log = SupabaseEventLog("https://p.supabase.co/", "svc", http=httpx.Client(transport=httpx.MockTransport(ok)))
    log.emit("list.run", client="northwind", campaign="c", actor="list_builder", data={"added": 3})
    path, key, body = sent[0]
    assert path == "/rest/v1/gtm_events" and key == "svc"
    assert body["type"] == "list.run" and body["data"] == {"added": 3}

    def down(req):
        raise httpx.ConnectError("down")

    SupabaseEventLog("https://p.supabase.co", "svc", http=httpx.Client(transport=httpx.MockTransport(down))).emit(
        "x", client="northwind")


def test_instantly_replies_answer_interest_and_blocklist():
    seen = []

    def handler(req):
        seen.append((req.method, req.url.path, dict(req.url.params), json.loads(req.content) if req.content else None))
        if req.url.path == "/api/v2/emails":
            return httpx.Response(200, json={"items": [{
                "id": "e1", "thread_id": "t1", "from_address_email": "Pat@Acme.com", "lead": "pat@acme.com",
                "eaccount": "dana@x.com", "subject": "Re: close", "body": {"text": "Tell me more"}}]})
        if req.url.path == "/api/v2/campaigns/analytics/steps":
            return httpx.Response(200, json=[{"step": 0, "variant": 1, "sent": 40, "unique_replies": 2}])
        return httpx.Response(200, json={})

    i = Instantly("key", client=client("https://api.instantly.ai/api/v2", handler), sleep=lambda s: None)
    [r] = i.list_replies("cmp")
    assert (r["id"], r["from"], r["text"]) == ("e1", "pat@acme.com", "Tell me more")
    assert seen[0][2]["email_type"] == "received" and seen[0][2]["campaign_id"] == "cmp"
    i.send_reply(reply_to_id="e1", eaccount="dana@x.com", subject="Re: close", text="Yes <b>sure</b>\n\nDana")
    body = seen[-1][3]
    assert seen[-1][1] == "/api/v2/emails/reply" and body["subject"] == "Re: close"
    assert body["reply_to_uuid"] == "e1" and "&lt;b&gt;" in body["body"]["html"]
    i.set_interest("cmp", "pat@acme.com", "interested")
    assert seen[-1][1] == "/api/v2/leads/update-interest-status" and seen[-1][3]["interest_value"] == 1
    i.set_interest("cmp", "pat@acme.com", "question")                 # no Instantly status for this: no call
    assert seen[-1][1] == "/api/v2/leads/update-interest-status" and len(seen) == 3
    i.block("pat@acme.com")
    assert seen[-1][1] == "/api/v2/block-lists-entries" and seen[-1][3] == {"bl_value": "pat@acme.com"}
    assert i.step_stats("cmp") == [{"step": 0, "variant": 1, "sent": 40, "replies": 2}]


def test_treg_people_search_pages_by_cursor_location_and_title(tmp_path):
    from gtm.providers.treg import TregClient
    from gtm.providers.treg_search import TregPeopleSource, row_to_lead
    sent = []

    def handler(req):
        body = json.loads(req.content)
        sent.append((req.url.path, body, req.headers.get("x-treg-route-max-cost")))
        if body.get("country") == "US" and body.get("title") == "Founder" and "cursor" not in body:
            # the shape Treg's routed people search actually returned
            return httpx.Response(200, headers={"x-treg-cost-micro": "20000"}, json={"output": {"people": [
                {"name": "Pat Lee", "title": "Founder", "company": "Acme", "location": "Austin, Texas",
                 "profile_url": "https://www.linkedin.com/in/pat", "summary": "Founder at Acme", "past_titles": [],
                 "title_match": True, "title_since": "2021"},
                {"name": "No Link", "title": "CEO", "company": "Nowhere"}], "next_cursor": "c2"}})
        if body.get("cursor") == "c2":
            return httpx.Response(200, json={"output": {"people": [], "next_cursor": None}})
        return httpx.Response(200, json={"output": {"people": [
            {"first_name": "Kim", "last_name": "Ng", "job_title": "CEO", "domain": "initech.co.uk"}]}})

    client = TregClient("tok", http=httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda s: None)
    f = filters(person_titles=["Founder", "CEO"], locations=["United States", "United Kingdom"])
    src = TregPeopleSource(client, tmp_path / "cursors.json", max_cost_usd=0.5)
    p1 = src.search(f, 1)
    [pat] = p1.leads
    assert (pat.first_name, pat.last_name, pat.company_name, pat.company_domain) == ("Pat", "Lee", "Acme", "")
    assert pat.linkedin_url == "https://www.linkedin.com/in/pat" and pat.location == "Austin, Texas" and p1.has_more
    assert sent[0][0] == "/call/treg.people.search" and sent[0][1]["title"] == "Founder"
    assert sent[0][1]["country"] == "US" and sent[0][2] == "0.500000" and src.spent_micro == 20000
    # a new object (next run) resumes from the saved cursor, then walks the other pairs
    src2 = TregPeopleSource(client, tmp_path / "cursors.json")
    assert src2.search(f, 2).leads == [] and sent[-1][1]["cursor"] == "c2"
    seen = [(b["country"], b["title"]) for b in (src2.search(f, n) and sent[-1][1] for n in (3, 4, 5))]
    assert seen == [("US", "CEO"), ("GB", "Founder"), ("GB", "CEO")]
    assert src2.search(f, 6).leads == [] and not src2.search(f, 7).has_more
    assert row_to_lead({"title": "CEO", "name": "Al"}) is None             # no domain and no profile link


def test_factory_uses_treg_search_without_apollo(monkeypatch, tmp_path):
    from gtm.config import Settings
    from gtm.providers.factory import build_providers
    for k in ("APOLLO_API_KEY", "APOLLO_API_KEY_ACME"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("TREG_API_KEY", "t")
    monkeypatch.setenv("INSTANTLY_API_KEY", "i")
    built = build_providers("acme", Settings(data_dir=tmp_path))
    assert built.missing == [] and built.providers.source.name == "treg"
    assert [e.__class__.__name__ for e in built.providers.enrichers] == ["TregEnricher"]
