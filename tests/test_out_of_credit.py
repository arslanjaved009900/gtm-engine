"""The Anthropic account out of credit: the AI steps wait and say so; everything else in the run goes on.
And each agent's waiting reasons in its agent_state.json."""

import json
from datetime import timedelta
from types import SimpleNamespace

import anthropic
import httpx2 as httpx
import pytest
from conftest import FakeLLM
from test_agents import SLUG, agent_campaign
from test_autopilot import ReplySender, _live, cfg, make_pipe, reply
from test_linkedin import MON_10_NY, _messaged, decision, fake_with_profiles, setup_campaign
from test_linkedin import make_ap as li_ap
from test_linkedin import state as li_state
from test_phase2 import FakeEnricher, FakeSender, person

from gtm import agentspec
from gtm.autopilot import Autopilot, RunReport
from gtm.config import Settings
from gtm.leads import LeadStore
from gtm.linkedin import LinkedInRunner
from gtm.llm import ClaudeLLM, OutOfCredit, is_out_of_credit
from gtm.schemas import Outcome, ReplyDecisions
from gtm.store import ClientStore

@pytest.fixture
def client(settings, brain, general_icp) -> ClientStore:
    s = ClientStore(settings.data_dir, "northwind")
    for doc, model in (("brain", brain), ("general_icp", general_icp)):
        s.save(doc, model)
        s.approve(doc, by="lead")
    return s


CREDIT = "400 Your credit balance is too low to access the Anthropic API."


class Broke:
    """An Anthropic account with no credit: every call fails as the API does."""

    def __init__(self):
        self.calls = 0
        self.cost_usd = 0.0

    def structured(self, **kw):
        self.calls += 1
        raise RuntimeError(CREDIT)

    def research(self, **kw):
        self.calls += 1
        raise RuntimeError(CREDIT)


# --------------------------------------------------------------------------- the LLM wrapper
def test_claude_llm_turns_the_credit_error_into_out_of_credit_and_stops_asking():
    sent = []

    def handler(request):
        sent.append(1)
        return httpx.Response(400, json={"type": "error", "error": {
            "type": "invalid_request_error", "message": "Your credit balance is too low to access the Anthropic API."}})

    api = anthropic.Anthropic(api_key="test", base_url="https://api.test", max_retries=0,
                              http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    llm = ClaudeLLM(Settings(), client=api)
    with pytest.raises(OutOfCredit) as e:
        llm.structured(system="S", prompt="p", schema=Outcome, effort="high")
    assert llm.out_of_credit and "credit balance is too low" in str(e.value) and len(sent) == 1
    with pytest.raises(OutOfCredit):
        llm.research(system="S", prompt="p", effort="high")
    assert len(sent) == 1                                     # no second request
    assert is_out_of_credit(RuntimeError("wrapped")) is False
    try:
        try:
            raise RuntimeError(CREDIT)
        except RuntimeError as inner:
            raise ValueError("step failed") from inner
    except ValueError as outer:
        assert is_out_of_credit(outer)


# --------------------------------------------------------------------------- the run goes on
def test_an_agent_without_ai_still_seeds_enriches_and_says_what_waits(client, settings):
    folder = agent_campaign(client)                       # kept: pat1@acme.com, pat2@initech.com (with emails)
    spec = json.loads((folder / "agent.json").read_text())
    for k in spec["preview"]["kept"]:
        k.pop("email")                                    # the app keeps no emails: they are looked up
    (folder / "agent.json").write_text(json.dumps(spec))
    llm = Broke()
    enricher = FakeEnricher({"apollo:1": "pat1@acme.com", "apollo:2": "pat2@initech.com"})
    pipe = make_pipe(client, settings, llm, enricher=enricher)
    r = Autopilot(pipe, cfg()).run()

    assert r.errors == [], r.errors
    leads = {x.key: x for x in LeadStore(folder).load()}
    assert {x.status for x in leads.values()} == {"qualified"}            # looked up, checked, ready
    assert leads["apollo:1"].email == "pat1@acme.com"
    assert llm.calls == 1                                 # the first refusal; nothing asked again
    note = r.note()
    assert "out of credit" in note and "every agent is paused" not in note
    assert f"{SLUG}: the Anthropic account to have credit again for writing its target and writing the emails" \
        in note
    assert "writing the emails" in note and "planning new campaigns" in note
    assert "topped up in the Claude Console (Plans & Billing)" in note
    st = agentspec.state(folder)
    assert st["preview_seeded"] and st["waiting"] and st["waiting_at"]
    assert any("out of credit" in w for w in st["waiting"])
    assert any(w.startswith("the Anthropic account to have credit again for writing its target") for w in st["waiting"])
    chat = (client.dir / "chat.jsonl")
    assert not chat.exists() or "out of credit" in chat.read_text()


def test_without_ai_nothing_unscored_is_paid_for_when_scoring_comes_first(client, settings, campaign_icp):
    """With a company-data source the list scores people before paying for their emails: without AI only the
    people scored before (or kept) are looked up."""
    folder = agent_campaign(client, preview={"kept": [], "rejected": []})
    client.save("campaign_icp", campaign_icp, campaign=SLUG)
    client.approve("campaign_icp", by="wizard", campaign=SLUG)
    agentspec.save_state(folder, {"icp_hash": agentspec.icp_hash(agentspec.load(folder)), "preview_seeded": "x"})
    unscored, scored = person(1, "acme.com"), person(2, "initech.com")
    scored.fit_score = 90
    LeadStore(folder).save([unscored, scored])
    enricher = FakeEnricher({"apollo:1": "pat@acme.com", "apollo:2": "pat@initech.com"})
    pipe = make_pipe(client, settings, Broke(), enricher=enricher)
    pipe.providers.companies = SimpleNamespace(describe=lambda leads: 0)
    ap = Autopilot(pipe, cfg())
    ap._out_of_credit("test")
    ap.advance_without_ai(SLUG)
    by_key = {x.key: x for x in LeadStore(folder).load()}
    assert enricher.calls == [["apollo:2"]]
    assert by_key["apollo:1"].status == "found" and by_key["apollo:2"].status == "qualified"
    assert "scoring 1 people before their emails are looked up" in ap.ai_waiting[SLUG]
    assert LeadStore(folder).state().get("next_page") is None              # no new search


def test_researched_leads_with_approved_emails_still_go_out_without_ai(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    folder = client.dir / "campaigns" / SLUG
    ready, waiting = person(2, "initech.com"), person(3, "hooli.com")
    ready.email, ready.status, ready.verification = "kim@initech.com", "researched", "verified"
    ready.variables = {"personal_line": "Saw the new office."}
    waiting.email, waiting.status, waiting.verification = "lee@hooli.com", "qualified", "verified"
    LeadStore(folder).save([*LeadStore(folder).load(), ready, waiting])
    sender = FakeSender()
    ap = Autopilot(make_pipe(client, settings, Broke(), sender=sender), cfg())
    ap._out_of_credit("test")
    ap.advance_without_ai(SLUG)
    assert [x["email"] for x in sender.uploads[0]] == ["kim@initech.com"]      # copy written and approved
    assert {x.email: x.status for x in LeadStore(folder).load()}["lee@hooli.com"] == "qualified"
    assert "researching and personalising 1 lead" in ap.ai_waiting[SLUG]


def test_no_copy_goes_out_unless_it_is_approved(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    folder = client.dir / "campaigns" / SLUG
    client.save("sequence", client.load("sequence", __import__("gtm.schemas", fromlist=["Sequence"]).Sequence,
                                         campaign=SLUG), campaign=SLUG)        # v2, not approved yet
    lead = person(2, "initech.com")
    lead.email, lead.status, lead.variables = "kim@initech.com", "researched", {"personal_line": "x"}
    LeadStore(folder).save([*LeadStore(folder).load(), lead])
    sender = FakeSender()
    ap = Autopilot(make_pipe(client, settings, Broke(), sender=sender), cfg())
    ap._out_of_credit("test")
    ap.advance_without_ai(SLUG)
    assert sender.uploads == [] and "reviewing the emails" in ap.ai_waiting[SLUG]


def test_tree_and_approved_drafts_still_run_while_ai_steps_are_skipped(client, settings):
    ap = Autopilot(make_pipe(client, settings, Broke()), cfg())
    ran = []

    def step(name, fail=False):
        def f():
            if fail:
                raise RuntimeError(CREDIT)                # the first AI call fails
            ran.append(name)
        f.__name__ = name
        setattr(ap, name, f)
    for name in ("send_approved", "sequences", "linkedin", "guard", "signals", "agent_setup", "plan", "analyze"):
        step(name)
    step("chat", fail=True)
    r = ap.run()
    assert r.errors == []
    assert {"send_approved", "sequences", "linkedin", "guard", "signals", "agent_setup"} <= set(ran)
    assert "plan" not in ran and "analyze" not in ran
    assert "acting on the team chat" in r.note() and "judging the email tests" in r.note()


# --------------------------------------------------------------------------- replies wait, and stop the lead
def test_email_replies_are_held_without_ai_and_answered_once_there_is_credit(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    folder = client.dir / "campaigns" / SLUG
    sender = ReplySender(replies=[reply(1, "Sure, how does it work?")])
    r = Autopilot(make_pipe(client, settings, Broke(), sender=sender), cfg(reply_mode="send")).run()
    assert r.errors == [] and sender.sent == []
    assert not (folder / "replies.jsonl").exists()
    held = json.loads((folder / "replies_held.json").read_text())
    assert held["r1"]["lead_email"] == "pat@acme.com"
    assert "reading and answering 1 new reply" in r.note()
    runner = LinkedInRunner(SimpleNamespace(store=client), client=None)
    assert "pat@acme.com" in runner._replied_anywhere()             # no further step to someone who answered
    # credit is back: the Reply Handler reads it, and the hold goes once it is logged
    llm = FakeLLM({"ReplyDecisions": [ReplyDecisions(decisions=[decision("r1")])]})
    Autopilot(make_pipe(client, settings, llm, sender=sender), cfg(reply_mode="send")).run()
    assert sender.sent and json.loads((folder / "replies.jsonl").read_text().splitlines()[0])["reply_id"] == "r1"
    Autopilot(make_pipe(client, settings, FakeLLM({}), sender=sender), cfg(reply_mode="send")).run()
    assert not (folder / "replies_held.json").exists()


def test_a_linkedin_reply_without_ai_stops_the_lead_and_is_read_again_later(client, settings):
    setup_campaign(client, n=1)
    fake, clock = fake_with_profiles(1), [MON_10_NY]
    _messaged(client, settings, fake, clock)
    fake.lead_writes("P1", "How does it work with NetSuite?")
    clock[0] += timedelta(hours=1)
    ap = li_ap(client, settings, fake, clock, llm=Broke(), reply_mode="send")
    ap.linkedin()
    row = li_state(client)["pat1@co1.com"]
    assert row["stage"] == "replied" and row.get("check_chat") and ap.no_ai and fake.sent == []
    assert not (client.dir / "campaigns" / SLUG / "replies.jsonl").exists()
    clock[0] += timedelta(hours=1)
    msg_id = fake.msgs["chat-P1"][0]["id"]
    llm = FakeLLM({"ReplyDecisions": [ReplyDecisions(decisions=[decision(f"li:{msg_id}")])]})
    li_ap(client, settings, fake, clock, llm=llm, reply_mode="send").linkedin()
    rows = (client.dir / "campaigns" / SLUG / "replies.jsonl").read_text().splitlines()
    assert len(rows) == 1 and fake.sent == [("chat-P1", "Happy to explain how it works.")]


# --------------------------------------------------------------------------- 3. waiting reasons per agent
def test_each_agent_gets_its_waiting_reasons_and_they_clear(client, settings, tmp_path):
    folder = agent_campaign(client)
    other = client.dir / "campaigns" / "other-agent"
    other.mkdir(parents=True)
    (other / "brief.yaml").write_text("{}")
    (other / "agent.json").write_text((folder / "agent.json").read_text())
    agentspec.save_state(folder, {"icp_hash": "abc", "preview_seeded": "x"})
    report = RunReport(waiting=[f"{SLUG}: outreach paused by you", f"{SLUG}: outreach paused by you",
                                "other-agent: a person to approve the emails",
                                f"a person to send reply drafts in {SLUG}", "calendar keys, to offer times",
                                *(f"{SLUG}: reason {i}" for i in range(9))])
    ap = SimpleNamespace(store=client, report=report, shared_waiting=["the next run (time limit reached)"],
                         campaigns=lambda: [SLUG, "other-agent"])
    agentspec.write_waiting(ap)
    st = agentspec.state(folder)
    assert st["icp_hash"] == "abc" and st["preview_seeded"] == "x" and st["waiting_at"]
    assert st["waiting"][:3] == ["the next run (time limit reached)", "outreach paused by you",
                                 f"a person to send reply drafts in {SLUG}"]
    assert len(st["waiting"]) == agentspec.WAITING_MAX
    assert agentspec.state(other)["waiting"] == ["the next run (time limit reached)", "a person to approve the emails"]
    agentspec.write_waiting(SimpleNamespace(store=client, report=RunReport(), shared_waiting=[],
                                            campaigns=lambda: [SLUG]))
    st = agentspec.state(folder)
    assert st["waiting"] == [] and st["icp_hash"] == "abc"


def test_a_run_writes_the_agents_waiting_reasons(client, settings):
    folder = agent_campaign(client)
    Autopilot(make_pipe(client, settings, FakeLLM({})), cfg()).run()
    st = agentspec.state(folder)
    assert agentspec.PAUSED_WAIT in st["waiting"] and st["preview_seeded"]


def test_signal_scout_searches_without_ai_and_keeps_the_people_for_scoring(settings, brain, general_icp,
                                                                           campaign_icp):
    from test_signals import MON_10_NY as SIGNALS_NOW
    from test_signals import agent_client, keyword_world

    from gtm.signals import load_state
    s, d = agent_client(settings, brain, general_icp, campaign_icp)
    ap = Autopilot(make_pipe(s, settings, Broke()), cfg(), wallclock=lambda: SIGNALS_NOW)
    ap.linkedin_client = keyword_world()
    ap.signals()
    assert ap.report.errors == [] and ap.no_ai
    assert LeadStore(d).load() == []                              # nobody added unscored
    assert load_state(d).get("backlog")                           # kept to score once there is credit
    assert "scoring the people its signals found" in ap.ai_waiting["signals-agent"]


# --------------------------------------------------------------------------- a fallback provider answers
class FakeFallback(FakeLLM):
    label, model, cost_usd = "DeepSeek", "deepseek-chat", 0.0

    def __init__(self, answers=None):
        super().__init__(answers or {})
        from collections import Counter
        self.cost_by_task = Counter()


def test_with_a_working_fallback_the_run_keeps_writing_and_says_who_wrote(client, settings, campaign_icp):
    from gtm.llm_fallback import FallbackLLM
    folder = agent_campaign(client)
    claude, fb = Broke(), FakeFallback({"CampaignICP": [campaign_icp]})
    llm = FallbackLLM(claude, fb)
    r = Autopilot(make_pipe(client, settings, llm), cfg()).run()
    assert claude.calls == 1 and fb.calls                 # Claude asked once, then the fallback did the work
    note = r.note()
    assert note.startswith("Claude is out of credit; writing with DeepSeek (deepseek-chat) instead.")
    assert note.count("writing with DeepSeek") == 1
    assert AI_CREDIT_TEXT not in note and not llm.out_of_credit
    st = json.loads((client.dir / "autopilot" / "status.json").read_text())
    assert st["last_report"]["notes"] == ["Claude is out of credit; writing with DeepSeek (deepseek-chat) instead"]
    assert not any("out of credit" in w for w in agentspec.state(folder)["waiting"])
    from gtm.chat import outbox
    assert sum("writing with DeepSeek" in m["text"] for m in outbox(client)) == 1


AI_CREDIT_TEXT = "the Anthropic account to have credit again"
