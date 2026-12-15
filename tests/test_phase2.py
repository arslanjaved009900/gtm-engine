import json

import pytest
from conftest import FakeLLM, make_sequence

from gtm.config import Caps
from gtm.guardian import GuardianState, monitor
from gtm.leads import Lead
from gtm.operator import LaunchError
from gtm.pipeline import Pipeline, Providers
from gtm.providers.base import CampaignStats, EnrichResult, SearchPage, SenderAccount
from gtm.schemas import (Assessments, LeadAssessment, LeadVariables, Personalization, ScoringCriterion,
                         VariableValue)
from gtm.store import ClientStore, GateError

C = "cfos-hiring-controllers"


def person(i: int, domain: str, first: str = "Pat", title: str = "CFO") -> Lead:
    return Lead(key=f"apollo:{i}", source="apollo", source_id=str(i), first_name=first, last_name="Lee",
                title=title, company_name=domain.split(".")[0].title(), company_domain=domain,
                company_info={"industry": "SaaS", "estimated_num_employees": "300"})


class FakeSource:
    name = "apollo"

    def __init__(self, pages):
        self.pages, self.calls = pages, []

    def search(self, filters, page):
        self.calls.append(page)
        leads = [lead.model_copy() for lead in self.pages[page - 1]] if page <= len(self.pages) else []
        return SearchPage(leads=leads, total=sum(map(len, self.pages)), page=page, has_more=page < len(self.pages))


class FakeEnricher:
    name = "apollo"

    def __init__(self, emails, cost=1):
        self.emails, self.cost, self.calls = emails, cost, []

    def enrich(self, leads, max_credits):
        self.calls.append([lead.key for lead in leads])
        result = EnrichResult()
        for i, lead in enumerate(leads):
            if result.credits_spent + self.cost > max_credits:
                result.skipped.update(lead.key for lead in leads[i:])
                break
            result.credits_spent += self.cost
            if lead.key in self.emails:
                result.emails[lead.key] = self.emails[lead.key]
        return result


class FakeVerifier:
    def __init__(self, results):
        self.results = results

    def verify(self, email):
        return self.results.get(email, "verified")


class FakeSender:
    def __init__(self, accounts=None, stats=None):
        self.accounts = accounts if accounts is not None else [
            SenderAccount("dana@getnorthwind.com", True, 98, 30)]
        self.stats = stats or CampaignStats()
        self.created, self.uploads, self.activated, self.paused, self.limits = [], [], [], [], []

    def list_accounts(self):
        return self.accounts

    def create_campaign(self, payload):
        self.created.append(payload)
        return "cmp-1"

    def add_leads(self, campaign_id, leads):
        self.uploads.append(leads)
        return {"leads_uploaded": len(leads)}

    def activate(self, campaign_id):
        self.activated.append(campaign_id)

    def pause(self, campaign_id):
        self.paused.append(campaign_id)

    def set_daily_limit(self, campaign_id, daily_limit):
        self.limits.append(daily_limit)

    def campaign_stats(self, campaign_id):
        return self.stats


@pytest.fixture
def store(settings, brain, general_icp, campaign_icp, brief):
    s = ClientStore(settings.data_dir, "northwind")
    general_icp.excluded_domains = ["globex.com"]
    campaign_icp.scoring = [ScoringCriterion(criterion="Multi-entity", weight=60, how_to_check="site"),
                            ScoringCriterion(criterion="Hiring controller", weight=40, how_to_check="jobs")]
    for doc, model in (("brain", brain), ("general_icp", general_icp)):
        s.save(doc, model)
        s.approve(doc, by="lead")
    s.save("campaign_icp", campaign_icp, campaign=C)
    s.approve("campaign_icp", by="lead", campaign=C)
    brief_data = brief.model_dump()
    brief_data.update(max_enrichment_credits=100, sender_emails=["dana@getnorthwind.com"],
                      daily_limit_per_inbox=80)
    (s.dir / "campaigns" / C).mkdir(parents=True, exist_ok=True)
    import yaml
    (s.dir / "campaigns" / C / "brief.yaml").write_text(yaml.safe_dump(brief_data))
    return s


def pipeline(store, settings, llm=None, source=None, enricher=None, verifier=None, sender=None):
    providers = Providers(source=source or FakeSource([]), enrichers=[enricher or FakeEnricher({})],
                          verifier=verifier or FakeVerifier({}), sender=sender or FakeSender())
    return Pipeline(store, llm, settings, providers=providers)


def events(store):
    return [json.loads(line) for line in (store.dir / "events.jsonl").read_text().splitlines()]


# ----------------------------------------------------------------------------- list builder
def test_build_list_suppresses_caps_enriches_and_verifies(store, settings):
    page1 = [person(1, "acme.com"), person(2, "acme.com"), person(3, "acme.com"),   # 3rd over company cap
             person(4, "globex.com"),                                               # excluded domain
             person(5, "initech.com", first=""),                                    # no first name
             person(6, "umbrella.com"), person(7, "hooli.com"), person(8, "stark.com")]
    emails = {"apollo:1": "pat1@acme.com", "apollo:2": "pat2@acme.com", "apollo:6": "pat@umbrella.com",
              "apollo:7": "pat@hooli.com"}                                           # 8 has no email
    verifier = FakeVerifier({"pat@umbrella.com": "invalid", "pat@hooli.com": "catch_all"})
    p = pipeline(store, settings, source=FakeSource([page1]), enricher=FakeEnricher(emails), verifier=verifier)

    r = p.build_list(C, limit=50)

    leads = {lead.key: lead for lead in p.lead_store(C).load()}
    assert r.added == 5 and r.exhausted
    assert leads["apollo:3"].reject_reason == "company cap reached"
    assert leads["apollo:4"].reject_reason.startswith("suppressed domain globex.com")
    assert leads["apollo:5"].reject_reason == "missing name or company domain"
    assert leads["apollo:8"].status == "no_email"
    assert leads["apollo:6"].reject_reason == "email invalid"
    assert leads["apollo:7"].reject_reason == "email catch_all"          # brief does not allow catch-alls
    assert [k for k, lead in leads.items() if lead.status == "verified"] == ["apollo:1", "apollo:2"]
    assert r.credits_spent == 5
    types = [e["type"] for e in events(store)]
    assert {"list.search_page", "list.enriched", "list.verified", "list.run"} <= set(types)


def test_credit_budget_stops_enrichment_and_run_resumes(store, settings):
    brief_path = store.dir / "campaigns" / C / "brief.yaml"
    brief_path.write_text(brief_path.read_text().replace("max_enrichment_credits: 100", "max_enrichment_credits: 2"))
    pages = [[person(i, f"co{i}.com") for i in range(1, 5)], [person(9, "co9.com")]]
    source = FakeSource(pages)
    enricher = FakeEnricher({f"apollo:{i}": f"p@co{i}.com" for i in range(1, 10)})
    p = pipeline(store, settings, source=source, enricher=enricher)

    p.build_list(C, limit=4)
    leads = p.lead_store(C).load()
    assert sum(lead.status == "verified" for lead in leads) == 2
    assert sum(lead.status == "found" for lead in leads) == 2        # waiting for budget, not marked no_email
    assert p.lead_store(C).state() == {"next_page": 2, "exhausted": False, "credits_spent": 2}

    p.build_list(C, limit=4)                                          # resumes from page 2, budget is spent
    assert source.calls == [1, 2]
    assert len(p.lead_store(C).load()) == 5


def test_never_emails_one_person_from_two_campaigns(store, settings):
    other = store.dir / "campaigns" / "other-campaign"
    other.mkdir(parents=True)
    taken = person(1, "acme.com")
    taken.email, taken.status = "pat1@acme.com", "uploaded"
    (other / "leads.jsonl").write_text(taken.model_dump_json() + "\n")
    p = pipeline(store, settings, source=FakeSource([[person(1, "acme.com"), person(2, "acme.com")]]),
                 enricher=FakeEnricher({"apollo:2": "pat1@acme.com"}))
    r = p.build_list(C, limit=10)
    assert r.skipped_duplicates == 1
    assert p.lead_store(C).load()[0].reject_reason == "duplicate email"


def test_build_list_needs_g1(settings, brain):
    s = ClientStore(settings.data_dir, "northwind")
    s.save("brain", brain)
    with pytest.raises(GateError):
        pipeline(s, settings).build_list(C, limit=10)


# ----------------------------------------------------------------------------- qualifier
def _verified(store, settings, n=3):
    leads = [person(i, f"co{i}.com") for i in range(1, n + 1)]
    for lead in leads:
        lead.email, lead.verification, lead.status = f"p@{lead.company_domain}", "verified", "verified"
    ls = pipeline(store, settings).lead_store(C)
    ls.save(leads)
    return ls


def test_qualifier_scores_from_icp_weights(store, settings):
    ls = _verified(store, settings, n=4)
    answer = Assessments(assessments=[
        LeadAssessment(lead_key="apollo:1", score=100, criteria_met=["Multi-entity", "Hiring controller"], criteria_unknown=[],
                       disqualifier_hit="", reason="3 entities, controller job open"),
        LeadAssessment(lead_key="apollo:2", score=99, criteria_met=["hiring controller"], criteria_unknown=[],   # model inflates score
                       disqualifier_hit="", reason="job open"),
        LeadAssessment(lead_key="apollo:3", score=100, criteria_met=["Multi-entity", "Hiring controller"], criteria_unknown=[],
                       disqualifier_hit="Single entity", reason="one entity"),
    ])                                                                 # apollo:4 not assessed
    p = pipeline(store, settings, llm=FakeLLM({"Assessments": [answer]}))
    r = p.qualify(C)
    leads = {lead.key: lead for lead in ls.load()}
    assert leads["apollo:1"].status == "qualified" and leads["apollo:1"].fit_score == 100
    assert leads["apollo:2"].fit_score == 40 and leads["apollo:2"].reject_reason == "fit score 40 < 60"
    assert leads["apollo:3"].reject_reason == "disqualified: Single entity"
    assert leads["apollo:4"].status == "verified"                      # retried next run
    assert (r.assessed, r.qualified, r.rejected) == (3, 1, 2)


# ----------------------------------------------------------------------------- research
def _qualified(store, settings):
    leads = [person(1, "acme.com"), person(2, "acme.com", first="Sam"), person(3, "hooli.com")]
    for lead in leads:
        lead.email, lead.verification, lead.status = f"{lead.first_name}@{lead.company_domain}".lower(), "verified", "qualified"
    pipeline(store, settings).lead_store(C).save(leads)


def _approve_sequence(store):
    store.save("sequence", make_sequence(), campaign=C)
    store.approve("sequence", by="lead", campaign=C)


def test_research_needs_g2_and_falls_back_safely(store, settings):
    _qualified(store, settings)
    with pytest.raises(GateError):
        pipeline(store, settings).research(C)
    _approve_sequence(store)

    good = VariableValue(name="personal_line", value="Saw Acme opened a second entity in Dublin this spring.",
                         source_url="https://acme.com/news", used_fallback=False)
    hype = VariableValue(name="personal_line", value="Love what you're doing at Acme, amazing growth!",
                         source_url="https://acme.com", used_fallback=False)
    llm = FakeLLM({"Personalization": [
        Personalization(leads=[LeadVariables(lead_key="apollo:1", values=[good], exclude_reason=""),
                               LeadVariables(lead_key="apollo:2", values=[hype], exclude_reason="")]),
        Personalization(leads=[]),                                    # hooli: model returned nothing
    ]})
    p = pipeline(store, settings, llm=llm)
    r = p.research(C)

    leads = {lead.key: lead for lead in p.lead_store(C).load()}
    fallback = make_sequence().personalization_variables[0].fallback
    assert leads["apollo:1"].variables["personal_line"].startswith("Saw Acme")
    assert leads["apollo:1"].variable_sources == {"personal_line": "https://acme.com/news"}
    assert leads["apollo:2"].variables["personal_line"] == fallback
    assert leads["apollo:3"].variables["personal_line"] == fallback
    assert all(lead.status == "researched" for lead in leads.values())
    assert (r.accounts, r.with_research, r.fallbacks) == (2, 1, 2)
    assert [c[0] for c in llm.calls].count("research") == 2           # once per company, not per lead
    assert (p.lead_store(C).dir / "research" / "acme.com.md").exists()


# ----------------------------------------------------------------------------- launch + guardian
def _researched(store, settings, catch_all=False):
    _approve_sequence(store)
    leads = [person(1, "acme.com"), person(2, "hooli.com")]
    for lead in leads:
        lead.email, lead.status = f"pat@{lead.company_domain}", "researched"
        lead.verification = "verified"
        lead.variables = {"personal_line": "Saw the controller role."}
    if catch_all:
        leads[1].verification = "catch_all"
    pipeline(store, settings).lead_store(C).save(leads)


def test_launch_creates_paused_campaign_once_with_capped_limit(store, settings):
    _researched(store, settings)
    sender = FakeSender()
    p = pipeline(store, settings, sender=sender)

    r = p.launch(C)
    assert r.created and r.uploaded == 2 and not r.activated and sender.activated == []
    payload = sender.created[0]
    assert payload["daily_limit"] == 30                               # brief asked for 80; hard cap is 30
    assert payload["email_list"] == ["dana@getnorthwind.com"]
    assert payload["open_tracking"] is False and payload["link_tracking"] is False
    steps = payload["sequences"][0]["steps"]
    # Instantly waits `delay` days AFTER a step: email 2 (day_offset 3) goes 3 days after email 1.
    assert steps[0]["delay"] == 3 and steps[1]["delay"] == 0
    assert "{{firstName}}" in steps[0]["variants"][0]["body"]
    assert "{{personal_line}}" in steps[0]["variants"][0]["body"]
    assert steps[0]["variants"][0]["body"].startswith("<div>Hi {{firstName}},</div><div><br></div>")
    uploaded = sender.uploads[0][0]
    assert uploaded["custom_variables"]["personal_line"] == "Saw the controller role."
    assert uploaded["custom_variables"]["sender_first_name"] == "Dana"

    r2 = p.launch(C, activate=True)                                   # idempotent: no second campaign
    assert not r2.created and r2.uploaded == 0 and len(sender.created) == 1
    assert sender.activated == ["cmp-1"]


def test_guardian_blocks_bad_senders_and_catch_all_heavy_lists(store, settings):
    _researched(store, settings, catch_all=True)                     # 1 of 2 = 50% catch-all
    cold = FakeSender(accounts=[SenderAccount("dana@getnorthwind.com", True, 40, 30)])
    with pytest.raises(LaunchError) as e:
        pipeline(store, settings, sender=cold).launch(C)
    assert "no healthy sender inbox" in str(e.value) and "catch-all share 50%" in str(e.value)
    assert cold.created == []


def test_launch_refuses_new_copy_on_old_campaign(store, settings):
    _researched(store, settings)
    p = pipeline(store, settings)
    p.launch(C)
    store.save("sequence", make_sequence(), campaign=C)
    store.approve("sequence", by="lead", campaign=C)
    with pytest.raises(LaunchError, match="runs sequence v1 but v2 is approved"):
        p.launch(C)


@pytest.mark.parametrize("sent,bounced,complaints,action,limit", [
    (40, 10, 0, "ok", 30),          # too few sends to judge
    (1000, 15, 0, "ok", 30),        # 1.5% bounce
    (1000, 20, 0, "throttle", 15),  # 2% bounce
    (1000, 30, 0, "pause", 0),      # 3% bounce
    (1000, 0, 1, "throttle", 15),   # 0.1% complaints
    (1000, 0, 3, "pause", 0),       # 0.3% complaints
])
def test_monitor_caps(sent, bounced, complaints, action, limit):
    d = monitor(caps=Caps(), stats=CampaignStats(sent=sent, bounced=bounced, complaints=complaints),
                current_limit=30, base_limit=30)
    assert (d.action, d.daily_limit) == (action, limit)


def test_guard_pauses_and_only_a_person_can_raise_the_ceiling(store, settings):
    _researched(store, settings)
    sender = FakeSender(stats=CampaignStats(sent=500, bounced=20))   # 4% bounce
    p = pipeline(store, settings, sender=sender)
    p.launch(C, activate=True)

    d = p.guard(C)
    assert d.action == "pause" and sender.paused == ["cmp-1"]
    assert GuardianState(store.dir / "campaigns" / C).ceiling(30) == 0
    with pytest.raises(LaunchError, match="daily limit is 0"):
        p.launch(C, activate=True)                                    # cannot relaunch around the pause
    GuardianState(store.dir / "campaigns" / C).reset(20, by="lead")
    assert GuardianState(store.dir / "campaigns" / C).ceiling(30) == 20
    assert "campaign.paused" in [e["type"] for e in events(store)]


def test_guard_throttles_live_campaign(store, settings):
    _researched(store, settings)
    sender = FakeSender(stats=CampaignStats(sent=1000, bounced=25))  # 2.5% bounce
    p = pipeline(store, settings, sender=sender)
    p.launch(C, activate=True)
    assert p.guard(C).action == "throttle" and sender.limits == [15]
    p.guard(C)
    assert sender.limits == [15]                                      # one step down, not a slide to zero


# ----------------------------------------------------------------------------- hourly bounce check
class GuardGateway:
    """Stands in for the worker gateway: serves one client's folder and records pushes."""

    def __init__(self, client_dir):
        self.files = {p.relative_to(client_dir).as_posix(): p.read_text()
                      for p in client_dir.rglob("*") if p.is_file()}
        self.pushed = []

    def __call__(self, action, **body):
        if action == "pull":
            return {"files": [{"path": p, "content": c} for p, c in self.files.items()]}
        if action == "push":
            self.pushed.extend(body["files"])
            self.files.update({f["path"]: f["content"] for f in body["files"]})
            return {"ok": True}
        raise AssertionError(action)


def test_hourly_check_pauses_a_bouncing_campaign_and_saves_it_to_the_page(store, settings):
    from gtm import guard_jobs
    _researched(store, settings)
    pipeline(store, settings).launch(C, activate=True)
    gw = GuardGateway(store.dir)
    sender = FakeSender(stats=CampaignStats(sent=500, bounced=20))       # 4% bounce

    report = guard_jobs.run(["northwind"], gw, make_sender=lambda client: sender)

    assert report.paused == [f"northwind/{C}"] and not report.errors
    assert sender.paused == ["cmp-1"]
    pushed = {f["path"] for f in gw.pushed}
    assert {f"campaigns/{C}/launch.json", f"campaigns/{C}/guardian.json", "events.jsonl"} <= pushed
    assert json.loads(gw.files[f"campaigns/{C}/launch.json"])["status"] == "paused"
    assert json.loads(gw.files[f"campaigns/{C}/guardian.json"])["daily_limit_ceiling"] == 0

    # Next hour: a paused campaign is left alone (only a person can restart it).
    again = guard_jobs.run(["northwind"], gw, make_sender=lambda client: sender)
    assert again.checked == [] and sender.paused == ["cmp-1"]


def test_hourly_check_skips_unlaunched_campaigns_and_keeps_going_after_a_failure(store, settings):
    from gtm import guard_jobs
    gw = GuardGateway(store.dir)                                         # nothing launched yet

    def broken(action, **body):
        raise SystemExit("Worker gateway refused pull: 500")

    calls = {"other": broken, "northwind": gw}
    report = guard_jobs.run(["other", "northwind"],
                            lambda action, **body: calls[body["client"]](action, **body),
                            make_sender=lambda client: FakeSender())
    assert report.checked == [] and gw.pushed == []
    assert len(report.errors) == 1 and report.errors[0].startswith("other:")


def test_clients_to_watch_parses_the_repository_variable():
    from gtm.guard_jobs import clients_to_watch
    assert clients_to_watch(" yurocket-b2b, Northwind,,yurocket-b2b ") == ["yurocket-b2b", "northwind"]
    assert clients_to_watch(None) == [] and clients_to_watch("") == []


def test_profile_only_leads_take_their_domain_from_the_email(store, settings):
    pat = Lead(key="treg:1", source="treg", source_id="1", first_name="Pat", last_name="Lee",
               company_name="Acme", linkedin_url="https://linkedin.com/in/pat")
    kim = Lead(key="treg:2", source="treg", source_id="2", first_name="Kim", last_name="Ng",
               company_name="Initech", linkedin_url="https://linkedin.com/in/kim")
    p = pipeline(store, settings, source=FakeSource([[pat, kim]]),
                 enricher=FakeEnricher({"treg:1": "pat@acme.com", "treg:2": "kim@gmail.com"}))
    p.build_list(C, limit=10)
    leads = {lead.key: lead for lead in p.lead_store(C).load()}
    assert leads["treg:1"].company_domain == "acme.com" and leads["treg:1"].status == "verified"
    assert leads["treg:2"].reject_reason == "personal email address"


def test_research_can_rule_a_lead_out(store, settings):
    _qualified(store, settings)
    _approve_sequence(store)
    line = VariableValue(name="personal_line", value="Saw Acme opened a second entity in Dublin this spring.",
                         source_url="https://acme.com/news", used_fallback=False)
    llm = FakeLLM({"Personalization": [
        Personalization(leads=[LeadVariables(lead_key="apollo:1", values=[line], exclude_reason=""),
                               LeadVariables(lead_key="apollo:2", values=[], exclude_reason="Competitor: sells the same service.")]),
        Personalization(leads=[LeadVariables(lead_key="apollo:3", values=[], exclude_reason="No open controller role found.")]),
    ]})
    p = pipeline(store, settings, llm=llm)
    r = p.research(C)
    leads = {lead.key: lead for lead in p.lead_store(C).load()}
    assert leads["apollo:1"].status == "researched"
    assert leads["apollo:2"].reject_reason == "research: Competitor: sells the same service."
    assert leads["apollo:3"].status == "rejected"
    assert r.excluded == 2


def test_sender_details_are_filled_at_upload_not_required_per_lead():
    from gtm.operator import SENDER_VARS, lead_payload, required_variables
    seq = make_sequence()
    seq.variants[0].steps[0].body += "\n\n{{sender_first_name}} at {{sender_company}}"
    assert not (required_variables(seq) & SENDER_VARS)
    lead = person(1, "acme.com")
    lead.email, lead.variables = "pat@acme.com", {"personal_line": "x", "sender_company": ""}
    cv = lead_payload(lead, "Arslan", "YuRocket")["custom_variables"]
    assert cv["sender_company"] == "YuRocket" and cv["sender_first_name"] == "Arslan"
