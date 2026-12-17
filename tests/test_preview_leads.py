"""Preview and seeded leads that can be contacted: Apollo id and LinkedIn kept, masked surnames treated as
unknown, enrichment by id or by first name and company, and the agent's own exclusions respected."""

import json

import httpx2 as httpx
import pytest
from conftest import FakeLLM
from test_agents import ICP, SLUG, agent_campaign, ap_for, kept
from test_autopilot import cfg, make_pipe
from test_phase2 import FakeEnricher, FakeSender, FakeVerifier
from test_providers import client as http_client

from gtm import agentspec
from gtm.autopilot import Autopilot
from gtm.leads import Lead, LeadStore
from gtm.linkedin import render
from gtm.listbuilder import ListBuilder, ListReport, Suppression
from gtm.operator import lead_payload
from gtm.pipeline import Providers
from gtm.providers.apollo import Apollo, name_detail
from gtm.providers.base import EnrichResult
from gtm.store import ClientStore

@pytest.fixture
def client(settings, brain, general_icp) -> ClientStore:
    s = ClientStore(settings.data_dir, "northwind")
    for doc, model in (("brain", brain), ("general_icp", general_icp)):
        s.save(doc, model)
        s.approve(doc, by="lead")
    return s


APOLLO_ID = "64a1b2c3d4e5f60718293a4b"


def app_kept(**kw):
    """What the app now saves in preview.kept: the Apollo person id and LinkedIn URL, a masked surname."""
    return {"name": "Kyle We***s", "title": "Head of Growth", "company": "Brightwave", "domain": "brightwave.io",
            "fit": 82, "id": APOLLO_ID, "linkedin_url": "https://www.linkedin.com/in/kyle-w-123/", **kw}


# --------------------------------------------------------------------------- 1. the lead from the preview
def test_preview_lead_keeps_the_apollo_id_and_linkedin_and_drops_a_masked_surname():
    lead = agentspec._lead_from_preview(app_kept(), apollo=True)
    assert (lead.key, lead.source, lead.source_id) == (f"apollo:{APOLLO_ID}", "apollo", APOLLO_ID)
    assert lead.linkedin_url == "https://www.linkedin.com/in/kyle-w-123/"
    assert (lead.first_name, lead.last_name) == ("Kyle", "")
    assert lead.fit_reasons == [agentspec.KEPT] and lead.fit_score == 100
    # an older item (no id): a preview lead, still without the masked surname
    old = agentspec._lead_from_preview({"name": "Kyle We***s", "title": "CEO", "company": "Brightwave",
                                        "domain": "brightwave.io", "fit": 80}, apollo=True)
    assert old.source == "preview" and old.last_name == "" and old.first_name == "Kyle"
    # a real surname is kept; a row of the person's own list never takes a bare id as an Apollo id
    assert agentspec._lead_from_preview(app_kept(name="Kyle Webbs")).last_name == "Webbs"
    assert agentspec._lead_from_preview({"name": "Ann Lee", "domain": "x.io", "id": "row-7"}).source == "preview"


def test_seeding_puts_the_apollo_id_lead_first_and_it_is_matched_by_id(client, settings):
    folder = agent_campaign(client, preview={"kept": [app_kept()], "rejected": []})
    ap = ap_for(client, settings, FakeLLM({}))
    assert agentspec.seed_preview(ap, SLUG, agentspec.load(folder)) == 1
    lead = LeadStore(folder).load()[0]
    assert lead.key == f"apollo:{APOLLO_ID}" and lead.linkedin_url and lead.last_name == ""


def test_masked_surname_is_unknown_for_identity_keys():
    keys = agentspec.person_keys(name="Kyle We***s", domain="brightwave.io")
    assert keys == {"name:kyle|brightwave.io"}


# --------------------------------------------------------------------------- 2. Apollo bulk match
def apollo(matches_for):
    sent = []

    def handler(req):
        body = json.loads(req.content)
        sent.append(body)
        return httpx.Response(200, json={"matches": matches_for(body["details"])})
    return Apollo("key", client=http_client("https://api.apollo.io", handler)), sent


def preview_lead(**kw) -> Lead:
    base = dict(key="preview:abc", source="preview", source_id="abc", first_name="Kyle", last_name="We***s",
                title="Head of Growth", company_name="Brightwave", company_domain="brightwave.io", fit_score=100)
    return Lead(**{**base, **kw})


KYLE = {"id": "p9", "first_name": "Kyle", "last_name": "Webbs", "title": "Head of Growth Marketing",
        "linkedin_url": "https://www.linkedin.com/in/kyle-webbs/", "email": "kyle@brightwave.io",
        "email_status": "verified", "organization": {"name": "Brightwave", "primary_domain": "brightwave.io"}}


def test_apollo_matches_a_seeded_lead_by_first_name_and_company_never_sending_the_masked_surname():
    a, sent = apollo(lambda details: [KYLE])
    r = a.enrich([preview_lead()], max_credits=10)
    assert sent[0]["details"] == [{"first_name": "Kyle", "domain": "brightwave.io", "organization_name": "Brightwave"}]
    assert "***" not in json.dumps(sent)
    assert r.emails == {"preview:abc": "kyle@brightwave.io"} and r.credits_spent == 1
    assert r.people["preview:abc"]["last_name"] == "Webbs"
    assert r.people["preview:abc"]["linkedin_url"] == "https://www.linkedin.com/in/kyle-webbs/"


def test_apollo_name_match_must_be_plainly_the_same_person():
    other_title = {**KYLE, "title": "Software Engineer"}
    a, _ = apollo(lambda details: [other_title])
    assert a.enrich([preview_lead()], max_credits=10).emails == {}            # another Kyle at the company
    other_company = {**KYLE, "organization": {"name": "Elsewhere", "primary_domain": "elsewhere.com"}}
    a, _ = apollo(lambda details: [other_company])
    assert a.enrich([preview_lead()], max_credits=10).emails == {}
    a, _ = apollo(lambda details: [None])
    r = a.enrich([preview_lead()], max_credits=10)
    assert r.emails == {} and r.credits_spent == 0
    # with a real surname the title need not match (people change titles)
    a, sent = apollo(lambda details: [other_title])
    r = a.enrich([preview_lead(last_name="Webbs")], max_credits=10)
    assert sent[0]["details"][0]["last_name"] == "Webbs" and r.emails == {"preview:abc": "kyle@brightwave.io"}
    # CEO and "Chief Executive Officer" are the same title
    a, _ = apollo(lambda details: [{**KYLE, "title": "Chief Executive Officer"}])
    assert a.enrich([preview_lead(title="CEO")], max_credits=10).emails


def test_apollo_id_and_name_batches_share_the_credit_cap():
    a, sent = apollo(lambda details: [KYLE if "first_name" in d else {"id": d["id"]} for d in details])
    by_id = Lead(key="apollo:p1", source="apollo", source_id="p1", first_name="Pat", last_name="L***")
    r = a.enrich([by_id, preview_lead()], max_credits=1)
    assert len(sent) == 1 and r.skipped == {"preview:abc"}
    assert name_detail(preview_lead(linkedin_url="https://www.linkedin.com/in/k/"))["linkedin_url"]


def test_the_list_builder_fills_the_real_name_and_profile_from_enrichment(tmp_path):
    class Named:
        name = "apollo"

        def enrich(self, leads, max_credits):
            return EnrichResult(emails={"preview:abc": "kyle@brightwave.io"}, credits_spent=1,
                                people={"preview:abc": {"first_name": "Kyle", "last_name": "Webbs", "title": "",
                                                        "linkedin_url": "https://www.linkedin.com/in/kyle-webbs/"}})
    lead = preview_lead()
    b = ListBuilder(client="c", campaign="x", leads=LeadStore(tmp_path), source=None, enrichers=[Named()],
                    verifier=FakeVerifier({}), events=type("E", (), {"emit": lambda *a, **k: None})(),
                    suppression=Suppression(set(), set()), known_keys=set(), known_emails=set(), max_per_company=3)
    report = ListReport()
    b.enrich([lead], 10, report)
    assert (lead.last_name, lead.email, lead.status) == ("Webbs", "kyle@brightwave.io", "enriched")
    assert lead.linkedin_url == "https://www.linkedin.com/in/kyle-webbs/" and lead.title == "Head of Growth"


def test_existing_seeded_leads_are_enriched_by_the_normal_pipeline(client, settings, campaign_icp):
    """The live case: seeded leads with no id and a masked surname, status found. The normal run looks them
    up (first name, domain, title check) and gives them the real name and email."""
    folder = agent_campaign(client)
    agentspec.save_state(folder, {"preview_seeded": "2026-12-10T00:00:00+00:00"})
    old = preview_lead(fit_reasons=[agentspec.KEPT])
    LeadStore(folder).save([old])
    a, sent = apollo(lambda details: [KYLE])
    pipe = make_pipe(client, settings, FakeLLM({"CampaignICP": [campaign_icp]}))
    pipe.providers = Providers(source=pipe.providers.source, enrichers=[a], verifier=FakeVerifier({}),
                               sender=FakeSender())
    Autopilot(pipe, cfg()).run()
    lead = LeadStore(folder).load()[0]
    assert sent and "***" not in json.dumps(sent)
    assert (lead.first_name, lead.last_name, lead.email) == ("Kyle", "Webbs", "kyle@brightwave.io")
    assert lead.status in ("verified", "qualified")


# --------------------------------------------------------------------------- 3. never in a message
def test_a_masked_surname_never_reaches_instantly_or_a_message():
    lead = preview_lead(email="kyle@brightwave.io")
    assert lead.surname == "" and lead_payload(lead, "Dana")["last_name"] == ""
    assert render("Hi {{first_name}} {{last_name}},", lead, "Dana", {}) == "Hi Kyle,"
    assert lead_payload(preview_lead(last_name="Webbs"), "Dana")["last_name"] == "Webbs"


# --------------------------------------------------------------------------- 4. exclusions
EXCL = "Outbound and lead generation agencies (competitors)"


def test_exclusion_matching_is_conservative():
    hit = agentspec.excluded_by
    assert hit(["Lead Generation Hubs"], [EXCL]) == EXCL
    assert hit(["Acme Outbound Agency"], [EXCL]) == EXCL
    assert hit(["Northwind Lead Analytics"], [EXCL]) == ""          # one shared word is not enough
    assert hit(["Brightwave"], [EXCL]) == ""
    assert hit(["Acme Agency"], ["Agencies"]) == "Agencies"           # a one-word exclusion
    assert hit(["Employee Navigator"], ["Companies with under 10 employees"]) == ""
    assert hit(["Customer Success Labs"], ["Existing customers"]) == ""
    assert hit(["Acme Marketing"], ["Marketing agencies"]) == ""
    assert hit(["Staffing and Recruiting"], ["Staffing and recruiting agencies"])   # an industry can match too


def test_kept_leads_that_match_an_exclusion_are_rejected_with_the_reason(client, settings):
    icp = {**ICP, "exclusions": [EXCL]}
    folder = agent_campaign(client, icp=icp, preview={"kept": [
        kept(1, "acme.com"), kept(2, "leadgenhubs.com", company="Lead Generation Hubs"),
        kept(3, "outbound.agency", company="Outbound Growth Agency")], "rejected": []})
    ap = ap_for(client, settings, FakeLLM({}))
    assert agentspec.seed_preview(ap, SLUG, agentspec.load(folder)) == 1
    leads = {x.company_name: x for x in LeadStore(folder).load()}
    assert leads["Acme"].status == "found"
    for name in ("Lead Generation Hubs", "Outbound Growth Agency"):
        assert leads[name].status == "rejected"
        assert leads[name].reject_reason == f"matches your exclusion: {EXCL}"
    assert agentspec.ContactGate(folder).allows(leads["Acme"])
    assert "left out 2 kept leads that match your exclusions" in "; ".join(ap.report.actions)
    feed = [json.loads(x) for x in (folder / "activity.jsonl").read_text().splitlines()]
    assert any(r["kind"] == "leads_excluded" and "Lead Generation Hubs" in r["detail"] for r in feed)


def test_leads_seeded_before_are_rejected_when_they_match_an_exclusion(client, settings):
    folder = agent_campaign(client, icp={**ICP, "exclusions": [EXCL]})
    agentspec.save_state(folder, {"preview_seeded": "2026-12-10T00:00:00+00:00"})
    seeded = preview_lead(company_name="Lead Generation Hubs", fit_reasons=[agentspec.KEPT])
    found = preview_lead(key="apollo:9", source="apollo", source_id="9", company_name="Lead Generation Hubs",
                         fit_reasons=["fits"])                      # found by the search: the Qualifier decides
    contacted = preview_lead(key="preview:zz", source_id="zz", company_name="Lead Generation Hubs",
                             status="uploaded")
    LeadStore(folder).save([seeded, found, contacted])
    ap = ap_for(client, settings, FakeLLM({}))
    agentspec.sync(ap)
    by_key = {x.key: x for x in LeadStore(folder).load()}
    assert by_key["preview:abc"].status == "rejected" and EXCL in by_key["preview:abc"].reject_reason
    assert by_key["apollo:9"].status == "found" and by_key["preview:zz"].status == "uploaded"


def test_fake_enricher_still_works_with_people(client, settings):
    # the waterfall keeps working with enrichers that do not report people
    assert FakeEnricher({}).enrich([preview_lead()], 5).people == {}
