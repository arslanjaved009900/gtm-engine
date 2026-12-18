import json

import pytest
from conftest import FakeLLM, make_critique, make_sequence
from test_phase2 import FakeEnricher, FakeSender, FakeSource, FakeVerifier, person

from gtm.autopilot import Autopilot, AutopilotSettings, code_checks_icp
from gtm.leads import LeadStore
from gtm.operator import LaunchRecord
from gtm.pipeline import Pipeline, Providers
from gtm.schemas import (Assessments, CampaignPlan, LeadAssessment, LeadVariables, Personalization,
                         PlannedCampaign, ReplyDecision, ReplyDecisions, Review, VariableValue)
from gtm.store import ClientStore

SLUG = "cfos-hiring-controllers"
OK = Review(approve=True, blocking_reasons=[], notes=["fine"], confidence=4)
NO = Review(approve=False, blocking_reasons=["targets an excluded segment"], notes=[], confidence=4)


def planned(name="CFOs hiring controllers", campaign_type="trigger", from_pool="") -> PlannedCampaign:
    return PlannedCampaign(name=name, priority=1, goal="8 positive replies from 400", offer_or_lead_magnet="Close benchmark",
                           cta_type="interest_check", segment_hint="SaaS 201-500, CFO, hiring controllers",
                           regions=["United States"], target_contacts_per_month=400, notes="Lead with P1.",
                           why_now="Hiring signals close pain.", expected_signal="1% positive replies", risks=[],
                           campaign_type=campaign_type, from_pool=from_pool)


@pytest.fixture
def client(settings, brain, general_icp) -> ClientStore:
    s = ClientStore(settings.data_dir, "northwind")
    for doc, model in (("brain", brain), ("general_icp", general_icp)):
        s.save(doc, model)
        s.approve(doc, by="lead")
    return s


class ReplySender(FakeSender):
    def __init__(self, replies=(), **kw):
        super().__init__(**kw)
        self._replies, self.sent, self.blocked, self.interest = list(replies), [], [], []

    def list_replies(self, campaign_id, limit=100):
        return self._replies

    def send_reply(self, **kw):
        self.sent.append(kw)

    def set_interest(self, campaign_id, lead_email, category):
        self.interest.append((lead_email, category))

    def block(self, value):
        self.blocked.append(value)

    def step_stats(self, campaign_id):
        return []


def make_pipe(store, settings, llm, sender=None, source=None, enricher=None):
    providers = Providers(source=source or FakeSource([]), enrichers=[enricher or FakeEnricher({})],
                          verifier=FakeVerifier({}), sender=sender or FakeSender())
    return Pipeline(store, llm, settings, providers=providers)


def cfg(**kw) -> AutopilotSettings:
    return AutopilotSettings(**{"enabled": True, "max_active_campaigns": 1,
                                "sender_emails": ["dana@getnorthwind.com"], **kw})


def test_off_by_default(client, settings):
    llm = FakeLLM({})
    r = Autopilot(make_pipe(client, settings, llm)).run()
    assert llm.calls == [] and "autopilot is off" in r.note()


def test_waits_for_profile_and_icp_approval(settings, brain):
    s = ClientStore(settings.data_dir, "northwind")
    s.save("brain", brain)
    r = Autopilot(make_pipe(s, settings, FakeLLM({})), cfg()).run()
    assert "approve the business profile" in r.note()


def test_plans_targets_writes_builds_and_launches_without_a_person(client, settings, campaign_icp):
    seq = make_sequence()
    leads = [person(1, "acme.com"), person(2, "initech.com")]
    llm = FakeLLM({
        "CampaignPlan": [CampaignPlan(campaigns=[planned()], skipped_ideas=[])],
        "CampaignICP": [campaign_icp],
        "Review": [OK, OK],
        "Sequence": [seq],
        "Critique": [make_critique(seq)],
        "Assessments": [Assessments(assessments=[
            LeadAssessment(lead_key=f"apollo:{i}", score=80, criteria_met=["Multi-entity"], criteria_unknown=[], disqualifier_hit="",
                           reason="fits") for i in (1, 2)])],
        "Personalization": [Personalization(leads=[LeadVariables(lead_key="apollo:1", values=[VariableValue(
            name="personal_line", value="Saw Acme opened a Dublin entity this spring.",
            source_url="https://acme.com/news", used_fallback=False)], exclude_reason="")]), Personalization(leads=[])],
    })
    sender = FakeSender()
    pipe = make_pipe(client, settings, llm, sender=sender, source=FakeSource([leads]),
                     enricher=FakeEnricher({"apollo:1": "pat@acme.com", "apollo:2": "pat@initech.com"}))

    r = Autopilot(pipe, cfg(leads_per_campaign=2)).run()

    assert r.errors == [], r.errors
    status = client.status()
    assert status[f"{SLUG}/campaign_icp"]["approved_by"] == "autopilot"
    assert status[f"{SLUG}/sequence"]["approved_by"] == "autopilot"
    assert sender.activated == ["cmp-1"] and len(sender.uploads[0]) == 2
    assert LaunchRecord(client.dir / "campaigns" / SLUG).load()["status"] == "active"
    state = json.loads((client.dir / "autopilot" / "status.json").read_text())
    assert state["campaigns"][SLUG]["stage"] == "live"
    assert (client.dir / "autopilot" / "plans" / "v1.json").exists()
    assert "planned campaign" in (client.dir / "autopilot" / "log.md").read_text()


def test_no_people_source_waits_instead_of_failing(client, settings, campaign_icp):
    seq = make_sequence()
    llm = FakeLLM({"CampaignPlan": [CampaignPlan(campaigns=[planned()], skipped_ideas=[])],
                   "CampaignICP": [campaign_icp], "Review": [OK, OK], "Sequence": [seq],
                   "Critique": [make_critique(seq)]})
    pipe = make_pipe(client, settings, llm)
    pipe.providers.source = None                       # neither an Apollo nor a Treg key
    r = Autopilot(pipe, cfg(), missing_keys=["APOLLO_API_KEY"]).run()
    assert r.errors == []
    assert "Apollo or Treg API key" in r.note()
    assert client.is_approved("campaign_icp", SLUG)
    assert not client.versions("sequence", SLUG)       # no emails are written before the segment is checked


def test_reviewer_rejections_redo_then_wait_for_a_person(client, settings, campaign_icp):
    llm = FakeLLM({"CampaignPlan": [CampaignPlan(campaigns=[planned()], skipped_ideas=[])],
                   "CampaignICP": [campaign_icp] * 3, "Review": [NO, NO, NO]})
    r = Autopilot(make_pipe(client, settings, llm), cfg(max_redos=2)).run()
    assert client.versions("campaign_icp", SLUG) == [1, 2, 3]
    assert not client.is_approved("campaign_icp", SLUG)
    assert "a person to review the campaign target" in r.note()
    feedback_prompts = [p for name, p in llm.calls if name == "CampaignICP"][1:]
    assert all("targets an excluded segment" in p for p in feedback_prompts)


def test_low_confidence_is_not_an_approval(client, settings, campaign_icp):
    unsure = Review(approve=True, blocking_reasons=[], notes=["cannot check the region"], confidence=2)
    llm = FakeLLM({"CampaignPlan": [CampaignPlan(campaigns=[planned()], skipped_ideas=[])],
                   "CampaignICP": [campaign_icp] * 2, "Review": [unsure, unsure]})
    Autopilot(make_pipe(client, settings, llm), cfg(max_redos=1)).run()
    assert not client.is_approved("campaign_icp", SLUG)


def test_code_checks_catch_bad_targets(campaign_icp, brain):
    campaign_icp.proof_ids_to_use = ["P9"]
    campaign_icp.scoring[0].weight = 70
    problems = code_checks_icp(campaign_icp, brain)
    assert any("sum to 70" in p for p in problems) and any("P9" in p for p in problems)


def _live(client, settings, campaign_icp):
    """A launched, active campaign with an approved target and emails."""
    import yaml
    folder = client.dir / "campaigns" / SLUG
    folder.mkdir(parents=True)
    (folder / "brief.yaml").write_text(yaml.safe_dump({"name": "CFOs", "goal": "g", "offer_or_lead_magnet": "o",
                                                       "sender_emails": ["dana@getnorthwind.com"]}))
    client.save("campaign_icp", campaign_icp, campaign=SLUG)
    client.approve("campaign_icp", by="lead", campaign=SLUG)
    seq = make_sequence()
    client.save("sequence", seq, campaign=SLUG)
    client.save("critique", make_critique(seq), campaign=SLUG)
    client.approve("sequence", by="lead", campaign=SLUG)
    lead = person(1, "acme.com")
    lead.email, lead.status, lead.verification = "pat@acme.com", "uploaded", "verified"
    LeadStore(folder).save([lead])
    LaunchRecord(folder).save({"campaign_id": "cmp-1", "sequence_version": 1, "status": "active"})


def reply(i, text, sender="pat@acme.com"):
    return {"id": f"r{i}", "thread_id": f"t{i}", "from": sender, "lead_email": sender,
            "eaccount": "dana@getnorthwind.com", "subject": "month-end close", "text": text, "sent_at": ""}


def test_replies_unsubscribe_answer_and_draft(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    sender = ReplySender(replies=[reply(1, "Remove me."), reply(2, "Sure, how does it work?", "kim@initech.com"),
                                  reply(3, "We are being sued, who are you?", "lee@hooli.com")])
    decisions = ReplyDecisions(decisions=[
        ReplyDecision(reply_id="r1", category="unsubscribe", summary="stop", answer="", needs_human=False,
                      follow_up_days=0, referred_contact="", offered_slot_ids=[], book_slot_id="", unanswered_question=""),
        ReplyDecision(reply_id="r2", category="question", summary="how", answer="Happy to explain.\n\nDana",
                      needs_human=False, follow_up_days=0, referred_contact="", offered_slot_ids=[], book_slot_id="", unanswered_question=""),
        ReplyDecision(reply_id="r3", category="objection", summary="legal", answer="Sorry for the trouble.",
                      needs_human=True, follow_up_days=0, referred_contact="", offered_slot_ids=[], book_slot_id="", unanswered_question="")])
    llm = FakeLLM({"ReplyDecisions": [decisions]})
    ap = Autopilot(make_pipe(client, settings, llm, sender=sender), cfg(reply_mode="send"))
    ap.replies()

    assert sender.blocked == ["pat@acme.com"]
    assert "pat@acme.com" in (client.dir / "suppression.txt").read_text()
    assert [s["reply_to_id"] for s in sender.sent] == ["r2"]                   # the flagged one is a draft
    rows = [json.loads(x) for x in (client.dir / "campaigns" / SLUG / "replies.jsonl").read_text().splitlines()]
    assert [r["status"] for r in rows] == ["suppressed", "answered", "draft"]

    ap.replies()                                                               # nothing new: no model call
    assert [n for n, _ in llm.calls] == ["ReplyDecisions"]


def test_draft_mode_never_sends(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    sender = ReplySender(replies=[reply(1, "Interested, send times")])
    llm = FakeLLM({"ReplyDecisions": [ReplyDecisions(decisions=[ReplyDecision(
        reply_id="r1", category="interested", summary="yes", answer="Great, Tuesday or Wednesday?",
        needs_human=False, follow_up_days=0, referred_contact="", offered_slot_ids=[], book_slot_id="", unanswered_question="")])]})
    r = Autopilot(make_pipe(client, settings, llm, sender=sender), cfg(reply_mode="draft"))
    r.replies()
    assert sender.sent == [] and sender.interest == [("pat@acme.com", "interested")]


def test_a_finished_campaign_frees_its_slot_for_a_new_plan(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    from datetime import datetime, timedelta, timezone
    old = (datetime.now(timezone.utc) - timedelta(days=15)).isoformat(timespec="seconds")
    (client.dir / "autopilot").mkdir()
    (client.dir / "autopilot" / "status.json").write_text(json.dumps(
        {"campaigns": {SLUG: {"stage": "live", "filled_at": old}}, "learnings": []}))
    ap = Autopilot(make_pipe(client, settings, FakeLLM({})), cfg())
    assert ap.active() == []
    assert ap.state["campaigns"][SLUG]["retired"] is True


def test_picks_healthy_matching_inboxes_when_none_are_set(client, settings, campaign_icp, brain):
    from gtm.providers.base import SenderAccount
    _live(client, settings, campaign_icp)
    folder = client.dir / "campaigns" / SLUG
    brief = json.loads(json.dumps(__import__("yaml").safe_load((folder / "brief.yaml").read_text())))
    brief["sender_emails"] = []
    (folder / "brief.yaml").write_text(json.dumps(brief))
    lead = person(2, "initech.com")
    lead.email, lead.status, lead.verification = "kim@initech.com", "researched", "verified"
    lead.variables = {"personal_line": "Saw the new office."}
    LeadStore(folder).save([*LeadStore(folder).load(), lead])
    LaunchRecord(folder).save({})
    sender = FakeSender(accounts=[
        SenderAccount("a@getnorthwind.com", True, 99, 15), SenderAccount("b@northwindhq.com", True, 97, 15),
        SenderAccount("c@northwindhq.com", True, 70, 15),       # warmup too low
        SenderAccount("d@northwindhq.com", False, 100, 15),     # disconnected
        SenderAccount("e@northwind.example", True, 100, 15),    # the main website domain
        SenderAccount("f@otherclient.com", True, 100, 15)])     # another client's inbox
    ap = Autopilot(make_pipe(client, settings, FakeLLM({}), sender=sender), cfg(sender_emails=[]))
    from gtm.autopilot import CampaignState
    ap._launch(SLUG, CampaignState())
    assert json.loads((folder / "brief.yaml").read_text())["sender_emails"] == ["a@getnorthwind.com",
                                                                                 "b@northwindhq.com"]
    assert sender.created[0]["email_list"] == ["a@getnorthwind.com", "b@northwindhq.com"]
    assert sender.created[0]["daily_limit"] == 2 * 15     # campaign total from the inboxes' real limits (15 each)
    assert sender.created[0]["email_gap"] == 9                         # at least 9 minutes between emails
    assert sender.activated == ["cmp-1"]


def test_out_of_claude_credit_stops_cleanly(client, settings):
    class Broke:
        def structured(self, **kw):
            raise RuntimeError("400 Your credit balance is too low to access the Anthropic API.")
    r = Autopilot(make_pipe(client, settings, Broke()), cfg()).run()
    assert r.errors == [] and "out of credit" in r.note()


def test_an_out_of_office_auto_reply_is_handled_without_the_model(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    away = {**reply(1, "I'm out of the office until January 5 with limited access to email."),
            "subject": "Automatic reply: month-end close"}
    sender = ReplySender(replies=[away, reply(2, "Sure, how does it work?", "kim@initech.com")])
    llm = FakeLLM({"ReplyDecisions": [ReplyDecisions(decisions=[ReplyDecision(
        reply_id="r2", category="question", summary="how", answer="Happy to explain.\n\nDana", needs_human=False,
        follow_up_days=0, referred_contact="", offered_slot_ids=[], book_slot_id="", unanswered_question="")])]})
    ap = Autopilot(make_pipe(client, settings, llm, sender=sender), cfg(reply_mode="send"))
    ap.replies()

    rows = {r["reply_id"]: r for r in (json.loads(x) for x in
            (client.dir / "campaigns" / SLUG / "replies.jsonl").read_text().splitlines())}
    assert rows["r1"]["category"] == "out_of_office" and rows["r2"]["category"] == "question"
    (_, prompt), = [(n, p) for n, p in llm.calls]                              # one model call, for r2 only
    assert "out of the office" not in str(prompt)
    assert [s["reply_to_id"] for s in sender.sent] == ["r2"]                   # no answer to the auto-reply
