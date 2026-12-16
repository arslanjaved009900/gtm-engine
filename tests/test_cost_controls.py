"""Segment check, emails after people, research early stop and spending limits."""
import json
from datetime import datetime, timezone

from conftest import FakeLLM, make_sequence
from test_autopilot import OK, SLUG, cfg, client, make_pipe, planned  # noqa: F401 - fixtures
from test_leadpool import _approved, write
from test_phase2 import FakeEnricher, FakeSource, person

from gtm.autopilot import Autopilot, CampaignState
from gtm.leads import LeadStore
from gtm.schemas import (Assessments, CampaignPlan, LeadAssessment, LeadVariables, Personalization)


def assess(n: int, score: int) -> Assessments:
    return Assessments(assessments=[
        LeadAssessment(lead_key=f"apollo:{i}", score=score, criteria_met=["Multi-entity"] if score >= 60 else [],
                       criteria_unknown=[], disqualifier_hit="", reason="r") for i in range(n)])


def today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def test_a_dead_segment_stops_before_any_email_is_written_or_looked_up(client, settings, campaign_icp):
    people = [person(i, f"co{i}.com") for i in range(12)]
    llm = FakeLLM({"CampaignPlan": [CampaignPlan(campaigns=[planned()], skipped_ideas=[])],
                   "CampaignICP": [campaign_icp], "Review": [OK], "Assessments": [assess(12, 20)]})
    enricher = FakeEnricher({})
    pipe = make_pipe(client, settings, llm, source=FakeSource([people, people]), enricher=enricher)
    ap = Autopilot(pipe, cfg())
    ap.plan()
    ap.advance_all()
    cs = ap._campaign(SLUG)
    assert cs.retired and cs.stop_reason.startswith("segment check: 0 of 12 sampled people fit")
    assert not client.versions("sequence", SLUG)                 # no emails paid for
    assert enricher.calls == []                                  # no email lookups paid for
    assert "Sequence" not in [name for name, _ in llm.calls]
    assert ap.state["scout_failures"] == [today()]


def test_a_good_segment_passes_and_emails_wait_for_enough_people(client, settings, campaign_icp):
    people = [person(i, f"co{i}.com") for i in range(12)]
    llm = FakeLLM({"CampaignPlan": [CampaignPlan(campaigns=[planned()], skipped_ideas=[])],
                   "CampaignICP": [campaign_icp], "Review": [OK], "Assessments": [assess(12, 80)]})
    pipe = make_pipe(client, settings, llm, source=FakeSource([people, [person(99, "more.com")]]))
    ap = Autopilot(pipe, cfg())
    ap.plan()
    ap._next_step(SLUG, cs := ap._campaign(SLUG))                # target
    ap._next_step(SLUG, cs)                                      # reviewer approves it
    assert ap._next_step(SLUG, cs) is True                       # segment check
    assert cs.scouted and cs.scout == "12 of 12 sampled people fit (100%)"
    counts = LeadStore(client.dir / "campaigns" / SLUG).counts()
    assert counts == {"found": 13}                               # kept, no email looked up yet
    # 12 fit but more can be found: the emails wait (MIN_READY_FOR_COPY is 20)
    ap._next_step(SLUG, cs)
    assert not client.versions("sequence", SLUG)


def test_lead_pool_and_older_campaigns_skip_the_check(client, settings, campaign_icp):
    write(client, "pool", [person(1, "a.com")])
    _approved(client, campaign_icp, "pool")
    ap = Autopilot(make_pipe(client, settings, FakeLLM({})), cfg())
    cs = ap._campaign("pool")
    assert ap._next_step("pool", cs) is True and cs.scouted and not cs.scout


def test_research_stops_when_most_leads_are_ruled_out(client, settings, campaign_icp):
    leads = []
    for i in range(14):
        lead = person(i, f"co{i}.com")
        lead.email, lead.verification, lead.fit_score = f"p{i}@co{i}.com", "verified", 80
        lead.move("qualified")
        leads.append(lead)
    write(client, "agencies", leads)
    _approved(client, campaign_icp, "agencies")
    seq = make_sequence()
    out = [Personalization(leads=[LeadVariables(lead_key=f"apollo:{i}", values=[], exclude_reason="no sales team")])
           for i in range(14)]
    llm = FakeLLM({"Personalization": out})
    pipe = make_pipe(client, settings, llm)
    r = pipe.research("agencies", max_accounts=40, stop_share=0.5)
    assert r.stopped_early.startswith("research ruled out 10 of 10 leads")
    assert r.accounts == 10                                      # the other 4 companies were not paid for
    assert seq.personalization_variables is not None


def test_daily_limit_pauses_every_agent(client, settings):
    llm = FakeLLM({})
    ap = Autopilot(make_pipe(client, settings, llm), cfg(max_usd_per_day=5))
    ap.state["spend"] = {"days": {today(): 5.01}, "campaigns": {}}
    r = ap.run()
    assert llm.calls == []
    assert "today's spending limit ($5.00 for AI and lead data) reached" in r.note()


def test_monthly_limit(client, settings):
    ap = Autopilot(make_pipe(client, settings, FakeLLM({})), cfg(max_usd_per_month=10))
    ap.state["spend"] = {"days": {today(): 4.0, today()[:8] + "01": 6.5}, "campaigns": {}}
    assert "this month's spending limit" in ap.run().note()


def test_run_spend_is_booked_to_the_day_and_the_campaign(client, settings, campaign_icp):
    write(client, "c", [])
    _approved(client, campaign_icp, "c")
    llm = FakeLLM({})
    llm.cost_usd = 0.0
    ap = Autopilot(make_pipe(client, settings, llm), cfg())
    ap._put("c", CampaignState(scouted=True))

    def costly(name, limit):
        llm.cost_usd += 0.75
        from gtm.listbuilder import ListReport
        return ListReport()
    ap.pipe.build_list = costly
    ap.advance("c")
    ap._save()
    led = json.loads((client.dir / "autopilot" / "status.json").read_text())["spend"]
    assert led["campaigns"]["c"] == 0.75 and led["days"][today()] == 0.75


def test_campaign_over_its_limit_stops(client, settings, campaign_icp):
    write(client, "pricey", [])
    _approved(client, campaign_icp, "pricey")
    ap = Autopilot(make_pipe(client, settings, FakeLLM({})), cfg(max_usd_per_campaign=8))
    ap._put("pricey", CampaignState(scouted=True))
    ap.state["spend"] = {"days": {}, "campaigns": {"pricey": 8.2}}
    ap.advance("pricey")
    cs = ap._campaign("pricey")
    assert cs.retired and cs.stop_reason.startswith("spending limit for one campaign ($8.00)")


def test_cost_per_lead_limit(client, settings, campaign_icp):
    lead = person(1, "a.com")
    lead.email = "p@a.com"
    lead.move("uploaded")
    write(client, "slowpay", [lead])
    _approved(client, campaign_icp, "slowpay")
    ap = Autopilot(make_pipe(client, settings, FakeLLM({})), cfg(max_usd_per_lead=0.5))
    ap._put("slowpay", CampaignState(scouted=True))
    ap.state["spend"] = {"days": {}, "campaigns": {"slowpay": 6.0}}
    ap.advance("slowpay")
    cs = ap._campaign("slowpay")
    assert cs.list_done and cs.stop_reason.startswith("cost per uploaded lead ($6.00)")


def test_strategist_waits_after_three_failed_segments_in_a_day(client, settings):
    llm = FakeLLM({})
    ap = Autopilot(make_pipe(client, settings, llm), cfg())
    ap.state["scout_failures"] = [today()] * 3
    ap.plan()
    assert llm.calls == [] and "3 planned segments had too few people" in ap.report.note()


def test_critic_reviewer_and_replies_run_on_the_mid_tier(settings):
    for task in ("Critique", "Review", "ReplyDecisions"):
        assert settings.models[task] == "claude-sonnet-5-5"
    assert "CampaignPlan" not in settings.models and "Sequence" not in settings.models   # strategy and copy: Opus


def test_replies_are_still_handled_at_the_daily_limit(client, settings):
    ap = Autopilot(make_pipe(client, settings, FakeLLM({})), cfg(max_usd_per_day=5))
    ap.state["spend"] = {"days": {today(): 9.0}, "campaigns": {}}
    ap._check_budget(limits=False)                               # no OutOfBudget: unsubscribes never wait


def test_customer_credits_stop_the_run_before_any_ai_call(client, settings):
    llm = FakeLLM({})
    r = Autopilot(make_pipe(client, settings, llm), cfg(), credit_usd_left=0.0).run()
    assert llm.calls == []
    assert "the account's credits are used up: buy credits to continue" in r.note()


def test_lead_data_counts_against_customer_credits(client, settings):
    pipe = make_pipe(client, settings, FakeLLM({}))
    pipe.providers.enrichers[0].spent_micro = 2_000_000          # $2 of lead data this run
    ap = Autopilot(pipe, cfg(), credit_usd_left=1.5)
    assert ap._data_cost() == 2.0
    assert "credits are used up" in ap.run().note()


def test_no_credit_limit_for_agency_clients(client, settings):
    ap = Autopilot(make_pipe(client, settings, FakeLLM({})), cfg())
    assert ap.credit_usd_left is None
    ap._check_budget()                                           # no customer credits: nothing raised
