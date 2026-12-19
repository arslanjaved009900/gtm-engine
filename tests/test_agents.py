"""Agents made in the app's Create Agent wizard (campaigns/<c>/agent.json, gtm/agentspec.py)."""

import json
from datetime import timedelta

import pytest
from conftest import FakeLLM, make_critique, make_sequence
from test_autopilot import OK, ReplySender, cfg, make_pipe
from test_linkedin import MON_10_NY, fake_with_profiles, setup_campaign
from test_phase2 import FakeEnricher, FakeSender, FakeSource, person
from test_sequence import TreeUnipile, tree_campaign
from test_sequence import make_ap as tree_ap
from test_sequence import run as tree_run

from gtm import agentspec
from gtm import sequence as sq
from gtm.approvals import lead_approvals, save_autonomy, load_autonomy
from gtm.autopilot import Autopilot, CampaignState
from gtm.leads import Lead, LeadStore
from gtm.operator import LaunchRecord
from gtm.schemas import CampaignICP, Personalization, ReplyDecision, ReplyDecisions
from gtm.store import ClientStore

SLUG = "cfos-hiring-controllers"

ICP = {"summary": "Finance leaders at multi-entity SaaS", "job_titles": ["CFO", "VP Finance"],
       "seniority": ["c_suite", "vp"], "industries": ["SaaS"], "company_types": ["B2B software"],
       "employee_ranges": ["201-500"], "locations": ["United States", "Canada"], "technologies": ["NetSuite"],
       "keywords": ["multi-entity"], "qualification": ["Must have more than one legal entity"],
       "exclusions": ["Agencies"]}


def kept(i, domain, **kw):
    return {"name": f"Pat{i} Lee", "title": "CFO", "company": domain.split(".")[0].title(), "domain": domain,
            "linkedin_url": f"https://www.linkedin.com/in/pat-{i}/", "email": f"pat{i}@{domain}",
            "location": "New York, United States", "employees": "300", "industry": "SaaS",
            "source": "apollo", "id": str(i), **kw}


def agent_doc(**kw) -> dict:
    return {"version": 1, "name": "CFOs hiring controllers", "sourcing": "on", "outreach": "off",
            "created_at": "2026-12-17T10:00:00Z", "created_by": "dana@getnorthwind.com",
            "source": {"kind": "website", "detail": {"option_id": "opt-1"}}, "icp": dict(ICP),
            "goal": "meetings", "channels": "email", "senders": {"linkedin": [], "mailboxes": []},
            "settings": {"skip_connections": True, "check_each_lead": False, "approve_messages": True},
            "preview": {"kept": [kept(1, "acme.com"), kept(2, "initech.com")],
                        "rejected": [{"lead": kept(3, "hooli.com"), "reason": "too small"}]}, **kw}


def write_agent(folder, **kw):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "agent.json").write_text(json.dumps(agent_doc(**kw)))


@pytest.fixture
def client(settings, brain, general_icp) -> ClientStore:
    s = ClientStore(settings.data_dir, "northwind")
    for doc, model in (("brain", brain), ("general_icp", general_icp)):
        s.save(doc, model)
        s.approve(doc, by="lead")
    return s


def agent_campaign(client, **kw):
    folder = client.dir / "campaigns" / SLUG
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "brief.yaml").write_text(json.dumps({
        "name": "CFOs hiring controllers", "goal": "Book meetings with finance leaders",
        "offer_or_lead_magnet": "Close benchmark", "cta_type": "interest_check", "segment_hint": "",
        "regions": ["United States"], "notes": ""}))
    write_agent(folder, **kw)
    return folder


def ap_for(client, settings, llm, sender=None, source=None, enricher=None, **kw):
    pipe = make_pipe(client, settings, llm, sender=sender, source=source, enricher=enricher)
    return Autopilot(pipe, cfg(**kw))


# --------------------------------------------------------------------------- 1. the target
def test_agent_target_is_the_persons_filled_by_the_strategist_and_approved_by_wizard(client, settings,
                                                                                     campaign_icp):
    folder = agent_campaign(client)
    llm = FakeLLM({"CampaignICP": [campaign_icp, campaign_icp]})
    ap = ap_for(client, settings, llm)
    assert agentspec.ensure_icp(ap, SLUG, CampaignState()) is True
    status = client.status()[f"{SLUG}/campaign_icp"]
    assert status["approved"] and status["approved_by"] == "wizard"
    icp = client.load("campaign_icp", CampaignICP, campaign=SLUG)
    f = icp.search_filters
    assert f.person_titles == ["CFO", "VP Finance"] and f.person_seniorities == ["c_suite", "vp"]
    assert f.industries_or_keywords == ["SaaS", "B2B software", "multi-entity"]
    assert (f.employee_ranges, f.locations, f.technologies) == (["201-500"], ["United States", "Canada"],
                                                                ["NetSuite"])
    assert f.job_posting_keywords == [] and f.exclude_keywords == []
    assert icp.trigger.name == "Hiring controllers"             # the strategist's part is kept
    assert "Agencies" in icp.disqualifiers and any("too small" in d for d in icp.disqualifiers)
    prompt = llm.calls[0][1]
    assert "target_chosen_by_the_client" in prompt and "Must have more than one legal entity" in prompt
    assert "business_brain" in prompt and [n for n, _ in llm.calls] == ["CampaignICP"]   # no reviewer
    # unchanged agent.json: nothing to do
    assert agentspec.ensure_icp(ap, SLUG, CampaignState()) is None and len(llm.calls) == 1
    # the person changes the ICP in the app: a new version, approved, and the search starts again
    LeadStore(folder).save_state({"next_page": 7, "exhausted": True})
    write_agent(folder, icp={**ICP, "locations": ["United Kingdom"]})
    assert agentspec.ensure_icp(ap, SLUG, CampaignState()) is True
    assert client.versions("campaign_icp", SLUG) == [1, 2] and client.is_approved("campaign_icp", SLUG)
    assert client.load("campaign_icp", CampaignICP, campaign=SLUG).search_filters.locations == ["United Kingdom"]
    assert LeadStore(folder).state() == {"next_page": 1, "exhausted": False}
    assert agentspec.state(folder)["icp_hash"] == agentspec.icp_hash(agent_doc(icp={**ICP, "locations":
                                                                                         ["United Kingdom"]}))


def test_signals_agent_is_stored_and_runs_off_its_icp(client, settings, campaign_icp):
    detail = {"keywords": ["month-end close"], "competitors": ["FloQast"], "hiring_roles": ["Controller"]}
    agent_campaign(client, source={"kind": "signals", "detail": detail})
    llm = FakeLLM({"CampaignICP": [campaign_icp]})
    assert agentspec.ensure_icp(ap_for(client, settings, llm), SLUG, CampaignState())
    assert "FloQast" in llm.calls[0][1] and client.is_approved("campaign_icp", SLUG)


# --------------------------------------------------------------------------- 2, 3, 5, 7: a whole run
def full_run_llm(campaign_icp):
    seq = make_sequence()
    return FakeLLM({"CampaignICP": [campaign_icp], "Sequence": [seq], "Critique": [make_critique(seq)],
                    "Review": [OK], "Personalization": [Personalization(leads=[]), Personalization(leads=[])]})


def test_paused_agent_prepares_everything_sends_nothing_then_starts(client, settings, campaign_icp):
    folder = agent_campaign(client)
    (client.dir / "suppression.txt").write_text("globex.com\n")
    doc = agent_doc()
    doc["preview"]["kept"].append(kept(4, "globex.com"))          # suppressed: never seeded
    (folder / "agent.json").write_text(json.dumps(doc))
    rejected_again = person(9, "hooli.com", first="Pat3")          # the person rejected in the preview
    rejected_again.linkedin_url = "https://www.linkedin.com/in/pat-3/"
    sender = FakeSender()
    llm = full_run_llm(campaign_icp)
    ap = ap_for(client, settings, llm, sender=sender, source=FakeSource([[rejected_again]]),
                enricher=FakeEnricher({}), leads_per_campaign=2)
    r = ap.run()
    assert r.errors == [], r.errors
    leads = {x.key: x for x in LeadStore(folder).load()}
    assert leads["apollo:1"].status == leads["apollo:2"].status == "researched"   # ready, not sent
    assert "apollo:4" not in leads
    assert leads["apollo:9"].status == "rejected" and leads["apollo:9"].reject_reason == "rejected by you"
    assert sender.created == [] and sender.uploads == [] and sender.activated == []
    assert "paused by you" in r.note() and "a person" not in r.note()
    assert json.loads((folder / "brief.yaml").read_text())["cta_type"] == "meeting"
    assert client.status()[f"{SLUG}/campaign_icp"]["approved_by"] == "wizard"
    stats = json.loads((folder / "stats.json").read_text())
    assert {k: stats[k] for k in ("contacted", "total_leads", "accepted", "replied", "interested", "meetings")} == \
        {"contacted": 0, "total_leads": 2, "accepted": 0, "replied": 0, "interested": 0, "meetings": 0}
    assert stats["updated_at"]

    write_agent(folder, outreach="on", goal="conversations")    # the person presses Start
    r = ap_for(client, settings, FakeLLM({}), sender=sender, leads_per_campaign=2).run()
    assert r.errors == [], r.errors
    assert [u["email"] for u in sender.uploads[0]] == ["pat1@acme.com", "pat2@initech.com"]
    assert sender.activated == ["cmp-1"]
    assert json.loads((folder / "brief.yaml").read_text())["cta_type"] == "interest_check"
    assert json.loads((folder / "stats.json").read_text())["contacted"] == 2
    assert json.loads((folder / "agent.json").read_text())["outreach"] == "on"   # the engine never writes it


def test_pausing_a_live_agent_pauses_its_email_campaign_and_start_resumes_it(client, settings):
    folder = agent_campaign(client)
    LaunchRecord(folder).save({"campaign_id": "cmp-1", "sequence_version": 1, "status": "active"})
    sender = FakeSender()
    ap = ap_for(client, settings, FakeLLM({}), sender=sender)
    agentspec.platforms(ap)
    agentspec.platforms(ap)                                          # once only
    assert sender.paused == ["cmp-1"] and LaunchRecord(folder).load()["agent_paused"]
    write_agent(folder, outreach="on")
    agentspec.platforms(ap)
    assert sender.activated == ["cmp-1"] and "agent_paused" not in LaunchRecord(folder).load()
    # the Guardian paused it meanwhile: only a person restarts that
    write_agent(folder, outreach="off")
    agentspec.platforms(ap)
    LaunchRecord(folder).save({**LaunchRecord(folder).load(), "paused_reason": ["bounces"]})
    write_agent(folder, outreach="on")
    agentspec.platforms(ap)
    assert sender.activated == ["cmp-1"]


def test_paused_agent_takes_no_tree_or_linkedin_step_and_holds_answers(client, settings):
    folder = tree_campaign(client, sq.template("linkedin_only", 1), n=2, status="qualified", emails=False)
    write_agent(folder, channels="linkedin")
    fake, clock = TreeUnipile(2), [MON_10_NY]
    ap = tree_run(client, settings, fake, clock)
    assert fake.visits == [] and fake.invites == []
    assert not (folder / "sequence_state.json").exists() or json.loads((folder / "sequence_state.json").read_text()) == {}
    assert "paused by you" in ap.report.note()
    # an answer queued before the pause becomes a draft for a person instead of going out
    with (folder / "replies.jsonl").open("w") as f:
        f.write(json.dumps({"reply_id": "li-1", "channel": "linkedin", "status": "queued", "chat_id": "c1",
                            "account_id": "acc-1", "answer": "Sure", "lead_email": "pat1@co1.com"}) + "\n")
    (folder / "linkedin_state.json").write_text(json.dumps({"pat1@co1.com": {"stage": "replied",
                                                                             "account_id": "acc-1"}}))
    tree_run(client, settings, fake, clock)
    row = json.loads((folder / "replies.jsonl").read_text())
    assert row["status"] == "draft" and fake.sent == []
    write_agent(folder, channels="linkedin", outreach="on")
    tree_run(client, settings, fake, clock)
    assert fake.visits == ["tok2"]                                 # pat1 replied: their path is over


def test_paused_agent_on_channels_json_sends_no_invitation(client, settings):
    folder = setup_campaign(client, n=1, email=False)
    write_agent(folder, channels="linkedin")
    fake, clock = fake_with_profiles(1), [MON_10_NY]
    from test_linkedin import make_ap as li_ap
    ap = li_ap(client, settings, fake, clock)
    ap.linkedin()
    assert fake.invites == [] and "paused by you" in ap.report.note()


# --------------------------------------------------------------------------- 4. settings
def test_skip_connections_drops_first_degree_leads(client, settings):
    folder = setup_campaign(client, n=1, email=False)
    write_agent(folder, channels="linkedin", outreach="on")
    fake, clock = fake_with_profiles(1), [MON_10_NY]
    fake.profiles["pat-1"]["specifics"]["network_distance"] = "FIRST_DEGREE"
    from test_linkedin import make_ap as li_ap
    li_ap(client, settings, fake, clock).linkedin()
    row = json.loads((folder / "linkedin_state.json").read_text())["pat1@co1.com"]
    assert row["stage"] == "stopped" and row["stop_reason"] == "already a connection"
    assert fake.invites == [] and fake.started == []
    # off: a connection gets the first message at once, as before
    write_agent(folder, channels="linkedin", outreach="on",
                settings={"skip_connections": False, "check_each_lead": False, "approve_messages": True})
    (folder / "linkedin_state.json").unlink()
    li_ap(client, settings, fake, clock).linkedin()
    assert len(fake.started) == 1


def test_skip_connections_ends_the_tree_path(client, settings):
    folder = tree_campaign(client, sq.template("linkedin_only", 1), n=1, status="qualified", emails=False)
    write_agent(folder, channels="linkedin", outreach="on")
    fake, clock = TreeUnipile(1), [MON_10_NY]
    fake.profiles["pat-1"]["specifics"]["network_distance"] = "FIRST_DEGREE"
    tree_run(client, settings, fake, clock)
    tree_run(client, settings, fake, clock)
    row = json.loads((folder / "sequence_state.json").read_text())["pat1@co1.com"]
    assert row["done"] and "already a LinkedIn connection" in row["stop_reason"]
    assert fake.visits == [] and fake.invites == []


def test_check_each_lead_holds_every_lead_until_a_person_approves_it(client, settings):
    folder = setup_campaign(client, n=3, email=True, linkedin=False)
    leads = LeadStore(folder).load()
    for x in leads:
        x.status, x.variables = "researched", {"personal_line": "Saw the Dublin entity."}
    LeadStore(folder).save(leads)
    LaunchRecord(folder).save({})
    write_agent(folder, outreach="on", preview={"kept": [], "rejected": []},
                settings={"skip_connections": True, "check_each_lead": True, "approve_messages": True})
    sender = FakeSender()
    ap = ap_for(client, settings, FakeLLM({}), sender=sender)
    ap.agent_setup()
    rows = lead_approvals(folder)
    assert sorted(rows) == ["apollo:1", "apollo:2", "apollo:3"] and {r["status"] for r in rows.values()} == {"pending"}
    assert rows["apollo:1"]["kind"] == "lead" and rows["apollo:1"]["email"] == "pat1@co1.com"
    assert "check 3 new leads" in ap.report.note()
    cs = CampaignState(scouted=True)
    assert ap._launch(SLUG, cs) is None and sender.uploads == []
    assert "check the new leads" in cs.waiting_for
    # the app approves one and rejects one
    path = folder / "approvals.jsonl"
    out = []
    for line in path.read_text().splitlines():
        r = json.loads(line)
        if r["key"] == "apollo:1":
            r.update(status="approved", decided_by="dana")
        if r["key"] == "apollo:2":
            r.update(status="rejected", decided_by="dana", reason="existing customer")
        out.append(json.dumps(r))
    path.write_text("\n".join(out) + "\n")
    ap = ap_for(client, settings, FakeLLM({}), sender=sender)
    ap.agent_setup()
    status = {x.key: (x.status, x.reject_reason) for x in LeadStore(folder).load()}
    assert status["apollo:2"] == ("rejected", "rejected by you in approvals: existing customer")
    ap._launch(SLUG, CampaignState(scouted=True))
    assert [u["email"] for u in sender.uploads[0]] == ["pat1@co1.com"]


def test_approve_messages_keeps_answers_as_drafts_until_the_ladder_has_earned_it(client, settings):
    folder = agent_campaign(client, outreach="on")
    LaunchRecord(folder).save({"campaign_id": "cmp-1", "sequence_version": 1, "status": "active"})
    reply = {"id": "r1", "from": "pat@acme.com", "lead_email": "pat@acme.com", "subject": "Re: close",
             "text": "How does it work?", "eaccount": "dana@getnorthwind.com"}
    sender = ReplySender([reply])
    d = ReplyDecision(reply_id="r1", category="question", summary="asked", answer="Here is how.",
                      needs_human=False, follow_up_days=0, referred_contact="", offered_slot_ids=[],
                      book_slot_id="", unanswered_question="")
    llm = FakeLLM({"ReplyDecisions": [ReplyDecisions(decisions=[d]), ReplyDecisions(decisions=[d])]})
    ap = ap_for(client, settings, llm, sender=sender, reply_mode="send")
    assert not agentspec.may_answer(ap, SLUG)
    ap.replies()
    assert sender.sent == [] and json.loads((folder / "replies.jsonl").read_text())["status"] == "draft"
    data = load_autonomy(client.dir)
    data["replies"]["approved_unchanged"] = 25
    save_autonomy(client.dir, data)
    assert agentspec.may_answer(ap, SLUG)
    write_agent(folder, outreach="off")
    assert not agentspec.may_answer(ap, SLUG)                     # paused: nothing goes out
    write_agent(folder, outreach="on",
                settings={"skip_connections": True, "check_each_lead": False, "approve_messages": False})
    data["replies"]["approved_unchanged"] = 0
    save_autonomy(client.dir, data)
    assert agentspec.may_answer(ap, SLUG)
    assert not agentspec.may_answer(ap_for(client, settings, llm, reply_mode="draft"), SLUG)


# --------------------------------------------------------------------------- 6. senders
def test_senders_restrict_linkedin_accounts_and_mailboxes(client, settings):
    folder = setup_campaign(client, n=2, email=False, accounts=[
        {"account_id": "acc-1", "name": "Dana Reyes", "timezone": "America/New_York", "enabled": True},
        {"account_id": "acc-2", "name": "Sam Ortiz", "timezone": "America/New_York", "enabled": True}])
    write_agent(folder, channels="linkedin", outreach="on",
                senders={"linkedin": ["acc-2"], "mailboxes": ["Sam@GetNorthwind.com"]})
    fake, clock = fake_with_profiles(2), [MON_10_NY]
    from test_linkedin import make_ap as li_ap
    li_ap(client, settings, fake, clock).linkedin()
    assert {a for a, _, _ in fake.invites} == {"acc-2"}
    LaunchRecord(folder).save({})
    ap_for(client, settings, FakeLLM({})).agent_setup()
    assert json.loads((folder / "brief.yaml").read_text())["sender_emails"] == ["sam@getnorthwind.com"]


# --------------------------------------------------------------------------- without agent.json
def test_campaigns_without_agent_json_are_untouched_but_get_stats(client, settings):
    folder = setup_campaign(client, n=2, email=True, linkedin=False)
    ap = ap_for(client, settings, FakeLLM({}), reply_mode="send")
    assert agentspec.may_answer(ap, SLUG) and not agentspec.paused(folder)
    assert all(agentspec.ContactGate(folder).allows(x) for x in LeadStore(folder).load())
    before = (folder / "brief.yaml").read_text()
    ap.agent_setup()
    agentspec.platforms(ap)
    assert (folder / "brief.yaml").read_text() == before and not (folder / "agent_state.json").exists()
    with (folder / "replies.jsonl").open("w") as f:
        for r in ({"category": "interested", "lead_email": "pat1@co1.com"},
                  {"category": "out_of_office", "lead_email": "pat2@co2.com"},
                  {"category": "question", "lead_email": "pat2@co2.com"}):
            f.write(json.dumps(r) + "\n")
    (client.dir / "meetings.json").write_text(json.dumps({"meetings": [
        {"email": "pat1@co1.com", "campaign": SLUG, "status": "booked", "booked_at": "2026-12-15T10:00:00Z"}]}))
    (folder / "linkedin_state.json").write_text(json.dumps({"pat1@co1.com": {"invited_at": "x", "accepted_at": "y"}}))
    agentspec.write_stats(client.dir, [SLUG])
    s = json.loads((folder / "stats.json").read_text())
    assert {k: s[k] for k in ("contacted", "total_leads", "accepted", "replied", "interested", "meetings")} == \
        {"contacted": 2, "total_leads": 2, "accepted": 1, "replied": 2, "interested": 1, "meetings": 1}


def test_unreadable_agent_json_counts_as_paused(client, settings):
    folder = agent_campaign(client)
    (folder / "agent.json").write_text("{not json")
    assert agentspec.paused(folder) and agentspec.is_agent(folder)


def test_tree_with_check_each_lead_only_lets_approved_people_in(client, settings):
    folder = tree_campaign(client, sq.template("linkedin_only", 1), n=2, status="qualified", emails=False)
    write_agent(folder, channels="linkedin", outreach="on", preview={"kept": [], "rejected": []},
                settings={"skip_connections": False, "check_each_lead": True, "approve_messages": True})
    fake, clock = TreeUnipile(2), [MON_10_NY]
    ap = tree_ap(client, settings, fake, clock)
    ap.agent_setup()
    lines = [json.loads(x) for x in (folder / "approvals.jsonl").read_text().splitlines()]
    for r in lines:
        if r["key"] == "apollo:1":
            r["status"] = "approved"
    (folder / "approvals.jsonl").write_text("".join(json.dumps(r) + "\n" for r in lines))
    clock[0] += timedelta(minutes=1)
    tree_run(client, settings, fake, clock)
    assert list(json.loads((folder / "sequence_state.json").read_text())) == ["pat1@co1.com"]
    assert fake.visits == ["tok1"]


# =========================================================================== Addendum A
def test_switches_and_the_old_status(tmp_path):
    def spec(**kw):
        (tmp_path / "agent.json").write_text(json.dumps(kw))
        return agentspec.sourcing_on(tmp_path), agentspec.outreach_on(tmp_path)
    assert spec() == (True, False)                                  # on Create: sourcing on, outreach off
    assert spec(sourcing="off", outreach="on") == (False, True)
    assert spec(status="paused") == (False, False) and spec(status="running") == (True, True)
    assert spec(status="running", outreach="off") == (True, False)  # the new switches win
    assert agentspec.paused(tmp_path)
    (tmp_path / "agent.json").unlink()
    assert agentspec.sourcing_on(tmp_path) and agentspec.outreach_on(tmp_path)   # not an agent


def test_sourcing_off_finds_no_one_new_but_finishes_the_people_it_has(client, settings, campaign_icp):
    folder = agent_campaign(client, sourcing="off")
    source = FakeSource([[person(9, "newco.com")]])
    sender = FakeSender()
    ap = ap_for(client, settings, full_run_llm(campaign_icp), sender=sender, source=source,
                enricher=FakeEnricher({}), leads_per_campaign=5)
    r = ap.run()
    assert r.errors == [], r.errors
    assert source.calls == []                                      # no search at all
    leads = {x.key: x.status for x in LeadStore(folder).load()}
    assert leads == {"apollo:1": "researched", "apollo:2": "researched"}
    assert "lead sourcing paused by you" in r.note() and sender.uploads == []


def test_source_more_request_grows_the_list_once_and_is_marked_done(client, settings, campaign_icp):
    folder = agent_campaign(client, outreach="off")
    LeadStore(folder).save_state({"exhausted": True, "next_page": 3})
    (folder / "requests.json").write_text(json.dumps({"items": [
        {"id": "q1", "kind": "source_more", "feedback": "Find 50 more like these", "at": "2026-12-17T09:00:00Z",
         "status": "open"},
        {"id": "q2", "kind": "rewrite_copy", "feedback": "Shorter, no jargon", "at": "2026-12-17T09:00:00Z",
         "status": "open"},
        {"id": "q3", "kind": "rebuild_icp", "feedback": "Only Canada", "at": "2026-12-17T09:00:00Z",
         "status": "open"}]}))
    (folder / "requests_done.json").write_text(json.dumps({"q3": {"done_at": "2026-12-16T09:00:00Z",
                                                                  "result": "done before"}}))
    before = (folder / "requests.json").read_text()
    ap = ap_for(client, settings, FakeLLM({}))
    cs = CampaignState(list_done=True, stop_reason="x")
    ap._put(SLUG, cs)
    ap.agent_setup()
    assert (folder / "requests.json").read_text() == before         # the app's file: never rewritten
    done = json.loads((folder / "requests_done.json").read_text())
    assert set(done) == {"q1", "q2", "q3"} and done["q1"]["done_at"] and done["q1"]["result"]
    assert done["q3"]["result"] == "done before"                     # done already: left alone
    cs = ap._campaign(SLUG)
    assert cs.pending_copy == "Shorter, no jargon" and not cs.list_done and not cs.stop_reason
    assert LeadStore(folder).state()["exhausted"] is False and agentspec.source_more(folder)
    feed = [json.loads(x) for x in (folder / "activity.jsonl").read_text().splitlines()]
    assert [x["kind"] for x in feed] == ["instruction_applied", "instruction_applied"]
    ap.agent_setup()                                                 # nothing open: nothing happens twice
    assert len((folder / "activity.jsonl").read_text().splitlines()) == 2
    agentspec.sourced(folder)
    assert not agentspec.source_more(folder)


def test_source_more_with_a_number_keeps_growing_until_the_list_holds_that_many_more(client, settings, campaign_icp):
    folder = agent_campaign(client, outreach="off")
    store = LeadStore(folder)
    people = lambda r: [Lead(key=f"apollo:{i}", source="apollo", source_id=str(i)) for i in r]  # noqa: E731
    store.save(people(range(3)))
    (folder / "requests.json").write_text(json.dumps({"items": [
        {"id": "q1", "kind": "source_more", "feedback": "Find 5 more leads", "n": 5,
         "at": "2026-12-17T09:00:00Z", "status": "open"}]}))
    ap = ap_for(client, settings, FakeLLM({}))
    ap._put(SLUG, CampaignState(list_done=True))
    ap.agent_setup()
    assert agentspec.source_more_left(folder) == 5
    store.save(people(range(6)))
    agentspec.sourced(folder, 3)                                     # 3 of 5 added: keeps going
    assert agentspec.source_more(folder) and agentspec.source_more_left(folder) == 2
    agentspec.sourced(folder, 0)                                     # the search ran dry: served
    assert not agentspec.source_more(folder) and agentspec.source_more_left(folder) == 0


def test_rebuild_icp_request_writes_a_new_target_with_the_feedback(client, settings, campaign_icp):
    folder = agent_campaign(client)
    llm = FakeLLM({"CampaignICP": [campaign_icp, campaign_icp]})
    ap = ap_for(client, settings, llm)
    agentspec.ensure_icp(ap, SLUG, CampaignState())
    (folder / "requests.json").write_text(json.dumps([
        {"id": "q1", "kind": "rebuild_icp", "feedback": "Only Canada", "at": "x", "status": "open"}]))
    cs = CampaignState()
    assert agentspec.take_requests(ap, SLUG, cs) == 1 and cs.pending_target == "Only Canada"
    assert json.loads((folder / "requests.json").read_text())[0]["status"] == "open"   # untouched
    assert "q1" in json.loads((folder / "requests_done.json").read_text())
    assert agentspec.take_requests(ap, SLUG, CampaignState()) == 0
    assert agentspec.ensure_icp(ap, SLUG, cs) is True and "Only Canada" in llm.calls[1][1]
    assert client.versions("campaign_icp", SLUG) == [1, 2]


def test_instructions_go_into_every_prompt_for_the_agent(client, settings, campaign_icp):
    from gtm.agents.qualifier import assess
    folder = agent_campaign(client, instructions=[
        {"id": "i1", "text": "Never mention pricing", "at": "x", "by": "dana", "source": "chat", "active": True},
        {"id": "i2", "text": "Old rule", "at": "x", "by": "dana", "source": "chat", "active": False}])
    assert agentspec.instructions(folder) == ["Never mention pricing"]
    text = agentspec.instructions_text(folder)
    assert text.startswith("The customer's instructions for this agent") and "Old rule" not in text
    llm = FakeLLM({"CampaignICP": [campaign_icp]})
    ap = ap_for(client, settings, llm)
    agentspec.ensure_icp(ap, SLUG, CampaignState())                 # ICP strategist
    assert "Never mention pricing" in llm.calls[0][1]
    assert "Never mention pricing" in ap.pipe._brief(SLUG).notes     # Copywriter (and challengers) read the brief
    from gtm.schemas import Assessments
    llm2 = FakeLLM({"Assessments": [Assessments(assessments=[])]})
    assess(llm2, settings, campaign_icp, [person(1, "acme.com")], instructions=text)   # list qualification
    assert "Never mention pricing" in llm2.calls[0][1]
    assert ap.pipe._instructions(SLUG) == text                       # replies and analyst rows carry it
    assert ap.pipe._instructions("other-campaign") == ""


def test_reply_handler_gets_the_customer_instructions(client, settings):
    folder = agent_campaign(client, outreach="on", instructions=[{"id": "i1", "text": "Always offer a call",
                                                                    "active": True}])
    LaunchRecord(folder).save({"campaign_id": "cmp-1", "sequence_version": 1, "status": "active"})
    reply = {"id": "r1", "from": "pat@acme.com", "lead_email": "pat@acme.com", "subject": "Re: close",
             "text": "How does it work?", "eaccount": "dana@getnorthwind.com"}
    d = ReplyDecision(reply_id="r1", category="question", summary="asked", answer="Here is how.",
                      needs_human=False, follow_up_days=0, referred_contact="", offered_slot_ids=[],
                      book_slot_id="", unanswered_question="")
    llm = FakeLLM({"ReplyDecisions": [ReplyDecisions(decisions=[d])]})
    ap_for(client, settings, llm, sender=ReplySender([reply]), reply_mode="draft").replies()
    assert "Always offer a call" in llm.calls[0][1]


# --------------------------------------------------------------------------- limits
def test_agent_invite_limit_holds_under_the_account_cap(client, settings):
    folder = setup_campaign(client, n=3, email=False)
    write_agent(folder, channels="linkedin", outreach="on", limits={"invites_per_day": 1,
                                                                    "messages_per_day": None,
                                                                    "emails_per_day": None})
    fake, clock = fake_with_profiles(3), [MON_10_NY]
    from test_linkedin import make_ap as li_ap
    li_ap(client, settings, fake, clock).linkedin()
    assert len(fake.invites) == 1
    clock[0] += timedelta(hours=2)
    li_ap(client, settings, fake, clock).linkedin()                  # same day: still one
    assert len(fake.invites) == 1
    assert agentspec.used_today(folder, clock[0])["invite"] == 1
    clock[0] += timedelta(days=1)
    li_ap(client, settings, fake, clock).linkedin()
    assert len(fake.invites) == 2


def test_daily_left_counts_tree_steps_and_email_limit_caps_the_plan(client, settings, tmp_path):
    from datetime import datetime, timezone
    from gtm.providers.base import SenderAccount
    cdir = client.dir / "campaigns" / "a"
    cdir.mkdir(parents=True)
    (cdir / "agent.json").write_text(json.dumps({"limits": {"invites_per_day": 5, "messages_per_day": 2,
                                                            "emails_per_day": 3}}))
    (cdir / "sequence_state.json").write_text(json.dumps({"x@y.com": {"history": [
        {"action": "message", "at": "2026-12-17T09:00:00+00:00"},
        {"action": "message", "at": "2026-12-16T09:00:00+00:00"},
        {"action": "email", "at": "2026-12-17T10:00:00+00:00"}]}}))
    left = agentspec.DailyLeft(client.dir, datetime(2026, 12, 17, 12, tzinfo=timezone.utc))
    assert left.allows("a", "message") and left.allows("a", "visit") and left.allows("b", "invite")
    left.spend("a", "message")
    assert not left.allows("a", "message")
    assert left._load("a") == {"invite": 5, "message": 0, "email": 2}
    pipe = make_pipe(client, settings, FakeLLM({}))
    (cdir / "brief.yaml").write_text(json.dumps({"name": "A", "goal": "g", "offer_or_lead_magnet": "o"}))
    _, cap = pipe.sending_plan("a", pipe._brief("a"), ["d@x.com", "e@x.com"],
                               [SenderAccount("d@x.com", True, 98, 30), SenderAccount("e@x.com", True, 98, 30)],
                               25, [])
    assert cap.total == 3                                            # never above the mailboxes either


# --------------------------------------------------------------------------- activity, stats, suggestions
def test_activity_keeps_the_last_500_lines(tmp_path):
    for i in range(505):
        agentspec.activity(tmp_path, "suggestion", f"t{i}")
    rows = [json.loads(x) for x in (tmp_path / "activity.jsonl").read_text().splitlines()]
    assert len(rows) == 500 and rows[0]["title"] == "t5" and rows[-1]["title"] == "t504"
    agentspec.activity(tmp_path, "leads_found", "3 found", count=3)
    last = json.loads((tmp_path / "activity.jsonl").read_text().splitlines()[-1])
    assert set(last) == {"at", "kind", "title", "detail", "count"} and last["count"] == 3


def test_stats_found_daily_and_activity_for_what_moved(client, settings):
    from datetime import datetime, timezone
    folder = setup_campaign(client, n=2, email=False)
    write_agent(folder, channels="linkedin", outreach="on")
    today = datetime.now(timezone.utc).date().isoformat()
    agentspec.write_stats(client.dir, [SLUG])                         # an agent starts from nothing: no events yet
    s = json.loads((folder / "stats.json").read_text())
    assert s["found"] == 2 and len(s["daily"]) == 90 and s["daily"][-1]["date"] == today
    assert set(s["daily"][0]) == {"date", "leads_found", "invites_sent", "messages_sent", "emails_sent", "replied",
                                  "interested", "meetings"}
    (folder / "linkedin_state.json").write_text(json.dumps({
        "pat1@co1.com": {"invited_at": f"{today}T10:00:00+00:00"},
        "pat2@co2.com": {"invited_at": f"{today}T10:05:00+00:00", "messaged_at": f"{today}T11:00:00+00:00"}}))
    (folder / "replies.jsonl").write_text(json.dumps({"category": "interested", "lead_email": "pat2@co2.com",
                                                      "at": f"{today}T12:00:00+00:00"}) + "\n")
    agentspec.activity(folder, "leads_found", "2 found", count=2)
    agentspec.write_stats(client.dir, [SLUG])
    s = json.loads((folder / "stats.json").read_text())
    d = s["daily"][-1]
    assert (d["invites_sent"], d["messages_sent"], d["replied"], d["interested"], d["leads_found"]) == (2, 1, 1, 1, 2)
    kinds = [json.loads(x)["kind"] for x in (folder / "activity.jsonl").read_text().splitlines()]
    assert kinds == ["leads_found", "invites_sent", "messages_sent", "replied", "interested"]
    agentspec.write_stats(client.dir, [SLUG])                         # nothing moved: no new lines
    assert len((folder / "activity.jsonl").read_text().splitlines()) == 5


def test_a_campaign_without_agent_json_gets_no_flood_of_old_events(client, settings):
    folder = setup_campaign(client, n=2, email=True, linkedin=False)
    (folder / "linkedin_state.json").write_text(json.dumps({"pat1@co1.com": {"invited_at": "2026-12-01T10:00:00Z"}}))
    agentspec.write_stats(client.dir, [SLUG])
    assert not (folder / "activity.jsonl").exists()
    assert json.loads((folder / "stats.json").read_text())["contacted"] == 2


def test_suggestions_one_per_kind_and_never_again_once_dismissed(client, settings, tmp_path):
    assert agentspec.suggest(tmp_path, "start_outreach", "Start outreach", "Ready.",
                             {"type": "apply", "patch": {"outreach": "on"}})
    assert not agentspec.suggest(tmp_path, "start_outreach", "Start outreach", "Ready.", {"type": "link", "href": "/"})
    path = tmp_path / "suggestions.json"
    before = path.read_text()
    item = json.loads(before)["items"][0]
    assert set(item) == {"id", "kind", "title", "detail", "action", "created_at", "status"} and item["status"] == "open"
    decisions = tmp_path / "suggestions_state.json"                  # the app's file, never the engine's
    decisions.write_text(json.dumps({item["id"]: {"status": "dismissed", "at": "x", "by": "dana"}}))
    assert agentspec.suggestion_status(tmp_path, item) == "dismissed"
    assert not agentspec.suggest(tmp_path, "start_outreach", "Start outreach", "Ready.", {"type": "link", "href": "/"})
    assert path.read_text() == before
    decisions.write_text(json.dumps({item["id"]: {"status": "applied", "at": "x", "by": "dana"}}))
    assert agentspec.suggest(tmp_path, "start_outreach", "Start outreach again", "Ready.",
                             {"type": "apply", "patch": {"outreach": "on"}})
    kinds = [json.loads(x)["kind"] for x in (tmp_path / "activity.jsonl").read_text().splitlines()]
    assert kinds == ["suggestion", "suggestion"]


def test_a_paused_agent_with_everything_ready_is_offered_start_outreach(client, settings, campaign_icp):
    folder = agent_campaign(client)
    sender = FakeSender()
    r = ap_for(client, settings, full_run_llm(campaign_icp), sender=sender, enricher=FakeEnricher({}),
               leads_per_campaign=2).run()
    assert r.errors == [], r.errors
    items = json.loads((folder / "suggestions.json").read_text())["items"]
    start = next(i for i in items if i["kind"] == "start_outreach")
    assert start["action"] == {"type": "apply", "patch": {"outreach": "on"}}
    kinds = [json.loads(x)["kind"] for x in (folder / "activity.jsonl").read_text().splitlines()]
    assert "copy_written" in kinds and "copy_approved" in kinds and "suggestion" in kinds


def test_the_feed_merges_the_apps_own_activity_file(tmp_path):
    agentspec.activity(tmp_path, "leads_found", "3 found", count=3, at="2026-12-17T10:00:00Z")
    (tmp_path / "activity_app.jsonl").write_text(json.dumps({"at": "2026-12-17T09:00:00Z",
                                                             "kind": "agent_created", "title": "Created"}) + "\n")
    assert [r["kind"] for r in agentspec._activity_rows(tmp_path)] == ["agent_created", "leads_found"]
    agentspec.activity(tmp_path, "suggestion", "x")
    assert len((tmp_path / "activity_app.jsonl").read_text().splitlines()) == 1   # never written by the engine


def test_csv_agent_reads_its_list_and_never_searches_without_a_target(tmp_path):
    from gtm.agentspec import seed_list, sourcing_on
    (tmp_path / "agent.json").write_text(json.dumps({"sourcing": "on", "source": {"kind": "csv"}, "icp": {}}))
    (tmp_path / "seed_leads.jsonl").write_text(
        json.dumps({"name": "Ada Lovelace", "company": "Acme", "email": "ada@acme.com"}) + "\nnot json\n")
    assert [r["email"] for r in seed_list(tmp_path)] == ["ada@acme.com"]
    assert not sourcing_on(tmp_path)
    (tmp_path / "agent.json").write_text(json.dumps({"sourcing": "on", "source": {"kind": "csv"},
                                                     "icp": {"job_titles": ["CFO"]}}))
    assert sourcing_on(tmp_path)


def test_a_running_campaign_turned_into_an_agent_keeps_its_target_and_search(client, settings, campaign_icp):
    folder = agent_campaign(client)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "agent.json").unlink(missing_ok=True)
    client.save("campaign_icp", campaign_icp, campaign=SLUG)
    client.approve("campaign_icp", by="dana", campaign=SLUG)
    LeadStore(folder).save_state({"next_page": 7, "exhausted": False})
    write_agent(folder, source={"kind": "campaign", "detail": {"campaign_icp_version": 1}})
    llm = FakeLLM({"CampaignICP": [campaign_icp]})
    ap = ap_for(client, settings, llm)
    assert agentspec.ensure_icp(ap, SLUG, CampaignState()) is None and llm.calls == []
    assert client.versions("campaign_icp", SLUG) == [1] and LeadStore(folder).state()["next_page"] == 7
    assert agentspec.state(folder)["icp_adopted"] is True
    write_agent(folder, source={"kind": "campaign"}, icp={**ICP, "locations": ["United Kingdom"]})
    assert agentspec.ensure_icp(ap, SLUG, CampaignState()) is True       # a later edit does rebuild it
