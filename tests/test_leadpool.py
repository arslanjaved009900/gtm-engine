import json

from conftest import FakeLLM
from test_autopilot import OK, SLUG, _live, cfg, client, make_pipe, planned  # noqa: F401 - fixtures
from test_phase2 import person

from gtm.autopilot import Autopilot, CampaignState
from gtm.leadpool import funnel, lead_pools, reason_group, seed_from_pool
from gtm.leads import LeadStore
from gtm.schemas import CampaignPlan


def rejected(i, reason, title="VP Sales", email=""):
    lead = person(i, f"co{i}.com", title=title)
    lead.fit_score = 30
    if email:
        lead.email, lead.verification = email, "verified"
    lead.reject(reason)
    return lead


def write(client, name, leads):
    folder = client.dir / "campaigns" / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "brief.yaml").write_text(json.dumps({"name": name, "goal": "g", "offer_or_lead_magnet": "o"}))
    LeadStore(folder).save(leads)
    return folder


def test_reason_groups():
    assert reason_group("fit score 40 < 70") == "below the fit bar"
    assert reason_group("disqualified: Pure distributor.") == "pure distributor"
    assert reason_group("research: no recent news") == "ruled out by research"


def test_pools_group_reusable_rejects_and_skip_dead_ones(client):
    leads = [rejected(i, "fit score 40 < 70", email=f"p{i}@co{i}.com" if i % 2 else "") for i in range(12)]
    leads += [rejected(100 + i, "disqualified: pure distributor", title="Owner") for i in range(10)]
    leads += [rejected(200 + i, "disqualified: direct competitor") for i in range(15)]       # never reused
    leads += [rejected(300 + i, "email invalid") for i in range(15)]                         # never reused
    leads += [rejected(400 + i, "disqualified: too small") for i in range(3)]                # too few
    write(client, "wholesale", leads)
    pools = lead_pools(client.dir)
    assert [(p["left_out_because"], p["people"]) for p in pools] == [("below the fit bar", 12),
                                                                     ("pure distributor", 10)]
    assert pools[0]["with_verified_email"] == 6 and pools[0]["top_titles"] == ["VP Sales (12)"]


def test_seeding_moves_people_once(client):
    leads = [rejected(i, "fit score 40 < 70", email=f"p{i}@co{i}.com" if i % 2 else "") for i in range(12)]
    write(client, "wholesale", leads)
    pid = lead_pools(client.dir)[0]["pool_id"]
    write(client, "sales-leaders", [])
    assert seed_from_pool(client.dir, pid, "sales-leaders") == 12
    new = LeadStore(client.dir / "campaigns" / "sales-leaders")
    assert new.counts() == {"verified": 6, "found": 6}
    assert all(lead.fit_score is None and not lead.reject_reason for lead in new.load())
    assert new.state()["exhausted"] is True and new.state()["from_pool"] == pid
    assert lead_pools(client.dir) == []                         # source rows are marked moved
    assert seed_from_pool(client.dir, pid, "sales-leaders") == 0


def test_strategist_sees_funnel_and_pools_and_plans_from_a_pool(client, settings):
    leads = [rejected(i, "fit score 40 < 70", email=f"p{i}@co{i}.com") for i in range(30)]
    write(client, "wholesale", leads)
    ap = Autopilot(make_pipe(client, settings, FakeLLM({})), cfg(max_active_campaigns=1))
    ap.state["campaigns"]["wholesale"] = {"retired": True, "stop_reason": "low yield"}
    pid = lead_pools(client.dir)[0]["pool_id"]
    llm = FakeLLM({"CampaignPlan": [CampaignPlan(campaigns=[planned("Sales leaders", "lead_pool", pid)],
                                                 skipped_ideas=[])]})
    ap.pipe.llm = llm
    ap.plan()
    prompt = llm.calls[0][1]
    assert "<lead_pools>" in prompt and pid in prompt and 'fit_rate:' in prompt and "low yield" in prompt
    assert "<lead_source>" in prompt
    brief = json.loads((client.dir / "campaigns" / "sales-leaders" / "brief.yaml").read_text())
    assert brief["campaign_type"] == "lead_pool" and brief["from_pool"] == pid
    assert LeadStore(client.dir / "campaigns" / "sales-leaders").counts() == {"verified": 30}
    assert "30 people from a lead pool" in ap.report.actions[0]


def test_unknown_pool_id_is_ignored(client, settings):
    llm = FakeLLM({"CampaignPlan": [CampaignPlan(campaigns=[planned("Ghost pool", "lead_pool", "nope-123456")],
                                                 skipped_ideas=[])]})
    ap = Autopilot(make_pipe(client, settings, llm), cfg())
    ap.plan()
    brief = json.loads((client.dir / "campaigns" / "ghost-pool" / "brief.yaml").read_text())
    assert brief["from_pool"] == "" and LeadStore(client.dir / "campaigns" / "ghost-pool").load() == []


def _approved(client, campaign_icp, name):
    from conftest import make_critique, make_sequence
    client.save("campaign_icp", campaign_icp, campaign=name)
    client.approve("campaign_icp", by="lead", campaign=name)
    seq = make_sequence()
    client.save("sequence", seq, campaign=name)
    client.save("critique", make_critique(seq), campaign=name)
    client.approve("sequence", by="lead", campaign=name)


def test_low_yield_retires_and_frees_the_slot(client, settings, campaign_icp):
    write(client, "wholesale", [rejected(i, "fit score 40 < 70") for i in range(125)])
    _approved(client, campaign_icp, "wholesale")
    ap = Autopilot(make_pipe(client, settings, FakeLLM({})), cfg(max_active_campaigns=1))
    ap._put("wholesale", CampaignState(stage="building_list"))
    assert ap.active() == ["wholesale"]
    ap.advance("wholesale")
    cs = ap._campaign("wholesale")
    assert cs.retired and cs.stop_reason.startswith("low yield: 0 of 125")
    assert ap.active() == [] and any("stopped early" in x for x in ap.state["learnings"])
    assert funnel(client.dir / "campaigns" / "wholesale")["fit_rate"] == 0


def test_no_progress_for_three_runs_stops(client, settings, campaign_icp):
    from gtm.listbuilder import ListReport
    write(client, "slow", [])
    _approved(client, campaign_icp, "slow")
    for run in range(3):
        ap = Autopilot(make_pipe(client, settings, FakeLLM({})), cfg())
        if run == 0:
            ap._put("slow", CampaignState(scouted=True))           # its segment check passed earlier
        ap.pipe.build_list = lambda name, limit: ListReport()      # searches, adds no one, spends nothing
        ap.advance("slow")
        assert ap._campaign("slow").runs_no_progress == (run + 1) % 3 or run == 2
    cs = ap._campaign("slow")
    assert cs.retired and cs.stop_reason.startswith("no progress for 3 runs")


def test_a_complete_live_list_frees_its_slot_but_keeps_sending(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    from gtm.leads import LeadStore as LS
    LS(client.dir / "campaigns" / SLUG).save_state({"exhausted": True})
    ap = Autopilot(make_pipe(client, settings, FakeLLM({})), cfg(max_widen_rounds=0))
    ap.advance(SLUG)
    cs = ap._campaign(SLUG)
    assert cs.list_done and not cs.retired and cs.stage == "live"
    assert cs.stop_reason.startswith("list complete: 1 people uploaded")
    assert ap.active() == [] and [n for n, _ in ap.live_campaigns()] == [SLUG]   # replies still handled


def test_a_live_campaign_whose_search_runs_out_is_widened_before_it_gives_up_its_place(client, settings,
                                                                                   campaign_icp):
    from gtm.leads import LeadStore as LS
    from gtm.schemas import WidenedSearch
    _live(client, settings, campaign_icp)
    LS(client.dir / "campaigns" / SLUG).save_state({"exhausted": True, "next_page": 9})
    wider = campaign_icp.search_filters.model_copy(update={"person_titles": ["CFO", "VP Finance", "Controller"]})
    from gtm.schemas import Review
    llm = FakeLLM({"WidenedSearch": [WidenedSearch(search_filters=wider, what_changed="added VP Finance and "
                                                   "Controller", same_persona_and_offer=True)],
                   "Review": [Review(approve=True, blocking_reasons=[], notes=[], confidence=5)]})
    ap = Autopilot(make_pipe(client, settings, llm), cfg())
    ap.advance(SLUG)
    cs = ap._campaign(SLUG)
    assert cs.widened == 1 and not cs.list_done and ap.active() == [SLUG]          # keeps its place
    assert client.is_approved("campaign_icp", SLUG)                                # the reviewer passed it
    assert client.load("campaign_icp", type(campaign_icp), campaign=SLUG).search_filters.person_titles[-1] == "Controller"
    assert any("search widened (round 1)" in a for a in ap.report.actions)


def test_widening_that_would_change_the_persona_gives_up_the_place_instead(client, settings, campaign_icp):
    from gtm.leads import LeadStore as LS
    from gtm.schemas import WidenedSearch
    _live(client, settings, campaign_icp)
    LS(client.dir / "campaigns" / SLUG).save_state({"exhausted": True})
    llm = FakeLLM({"WidenedSearch": [WidenedSearch(search_filters=campaign_icp.search_filters,
                                                   what_changed="would need sales leaders",
                                                   same_persona_and_offer=False)]})
    ap = Autopilot(make_pipe(client, settings, llm), cfg())
    ap.advance(SLUG)
    cs = ap._campaign(SLUG)
    assert cs.list_done and "would change who it's for" in cs.stop_reason and ap.active() == []


def test_a_slot_freed_during_the_run_is_planned_in_the_same_run(client, settings, campaign_icp):
    write(client, "wholesale", [rejected(i, "fit score 40 < 70") for i in range(125)])
    _approved(client, campaign_icp, "wholesale")
    llm = FakeLLM({"CampaignPlan": [CampaignPlan(campaigns=[planned()], skipped_ideas=[])]})
    ap = Autopilot(make_pipe(client, settings, llm), cfg(max_active_campaigns=1))
    ap._put("wholesale", CampaignState(stage="building_list"))
    ap.run()
    assert ap._campaign("wholesale").retired
    assert [n for n, _ in llm.calls] == ["CampaignPlan"] and (client.dir / "campaigns" / SLUG).exists()
