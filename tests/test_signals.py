"""Signal Scout (gtm/signals.py): LinkedIn intent signals -> leads, within the accounts' daily search budget."""

import json
from datetime import timedelta

import pytest
from conftest import FakeLLM, make_sequence
from test_autopilot import cfg, make_pipe
from test_linkedin import MON_10_NY
from test_phase2 import FakeEnricher

from gtm import linkedin as li
from gtm import signals as sg
from gtm.agents.copywriter import write_linkedin, write_sequence
from gtm.agents.researcher import personalize
from gtm.autopilot import Autopilot
from gtm.checks import check_linkedin
from gtm.leads import Lead, LeadStore, contact_key
from gtm.operator import lead_payload, required_variables
from gtm.providers.unipile import PushBack, Throttled, Unipile
from gtm.schemas import Assessments, LeadAssessment, LinkedInCopy, Personalization
from gtm.store import ClientStore

ICP = {"summary": "Finance leaders", "job_titles": ["CFO", "VP Finance"], "seniority": [],
       "industries": ["SaaS"], "employee_ranges": ["51-1000"], "locations": ["United States"],
       "keywords": ["month-end close"], "exclusions": ["Agencies"]}


def user(pub, name, headline, location="Austin, Texas, United States", kind="individual"):
    return {"object": "User", "id": f"ACo{pub}", "type": kind, "public_identifier": pub, "display_name": name,
            "first_name": name.split()[0], "last_name": name.split()[-1], "description": headline,
            "profile_url": f"https://www.linkedin.com/in/{pub}", "specifics": {"location": location}}


def profile(pub, name, title, company, size=(201, 500), location="Austin, Texas, United States"):
    return {"object": "UserProfile", "id": f"ACo{pub}", "public_identifier": pub, "display_name": name,
            "first_name": name.split()[0], "last_name": name.split()[-1], "location": location,
            "profile_url": f"https://www.linkedin.com/in/{pub}",
            "specifics": {"experience": [{"company": {"id": "9", "name": company,
                                                      "headcount_range": {"from": size[0], "to": size[1]}},
                                          "job_title": title}]}}


class SignalUnipile:
    """Unipile v2 as the scout sees it: searches, post lists, reactions, comments, profiles. Records calls."""

    def __init__(self):
        self.calls: list[tuple] = []
        self.posts: dict[str, list[dict]] = {}          # keyword or user id -> posts
        self.comments: dict[str, list[dict]] = {}       # post id -> pages of rows
        self.reactions: dict[str, list[dict]] = {}
        self.profiles: dict[str, dict] = {}
        self.companies: list[dict] = []
        self.jobs: list[dict] = []
        self.people: list[dict] = []
        self.sales: list[dict] = []
        self.products: dict = {}
        self.fail: Exception | None = None

    def _log(self, *a):
        self.calls.append(a)
        if self.fail:
            raise self.fail

    def account(self, account_id):
        return {"object": "Account", "id": account_id, "status": "running",
                "metadata": {"products_connection_status": self.products}}

    def search_posts(self, acc, keywords="", **kw):
        self._log("search_posts", keywords, kw)
        return {"data": self.posts.get(keywords, []), "next_cursor": None}

    def user_posts(self, acc, user_id, **kw):
        self._log("user_posts", user_id, kw)
        return {"data": self.posts.get(user_id, [])}

    def _paged(self, store, name, post_id, cursor):
        self._log(name, post_id, cursor)
        pages = store.get(post_id, [[]])
        i = int(cursor or 0)
        return {"data": pages[i] if i < len(pages) else [], "next_cursor": str(i + 1) if i + 1 < len(pages) else None}

    def post_comments(self, acc, post_id, limit=50, cursor=""):
        return self._paged(self.comments, "post_comments", post_id, cursor)

    def post_reactions(self, acc, post_id, limit=50, cursor=""):
        return self._paged(self.reactions, "post_reactions", post_id, cursor)

    def user_profile(self, acc, user_id, sections=("linkedin_experience_preview",)):
        self._log("user_profile", user_id)
        for p in self.profiles.values():
            if user_id in (p["id"], p["public_identifier"]):
                return p
        from gtm.providers.unipile import NotFound
        raise NotFound("no such user")

    def search_companies(self, acc, keywords, cursor=""):
        self._log("search_companies", keywords)
        return {"data": self.companies}

    def search_people(self, acc, **kw):
        self._log("search_people", kw)
        return {"data": self.people}

    def search_jobs(self, acc, keywords, **kw):
        self._log("search_jobs", keywords, kw)
        return {"data": self.jobs}

    def search_parameters(self, acc, kind, keywords, limit=3):
        self._log("search_parameters", kind, keywords)
        return [{"object": "SearchParameter", "id": "103644278", "name": keywords}]

    def sales_search_people(self, acc, **kw):
        self._log("sales_search_people", kw)
        return {"data": self.sales}


def post(pid, author=None):
    return {"object": "Post", "id": pid, "share_url": f"https://www.linkedin.com/feed/update/{pid}",
            "author": author or user("someone", "Some One", "Writer", kind="individual"), "text": "secret words"}


def comment(u):
    return {"object": "Comment", "id": "c-" + u["public_identifier"], "text": "Great point", "author": u}


def reaction(u):
    return {"object": "Reaction", "value": "LIKE", "is_sender": False, "sender": u}


@pytest.fixture
def cdir(tmp_path):
    d = tmp_path / "client" / "campaigns" / "signals-agent"
    d.mkdir(parents=True)
    write(d)
    (tmp_path / "client" / "linkedin").mkdir()
    (tmp_path / "client" / "linkedin" / "accounts.json").write_text(json.dumps(
        [{"account_id": "acc_1", "name": "Dana", "timezone": "America/New_York"}]))
    return d


def write(d, signals=None, **kw):
    spec = {"version": 1, "name": "Signals", "sourcing": "on", "outreach": "on", "channels": "linkedin",
            "source": {"kind": "signals"}, "icp": ICP,
            "signals": signals if signals is not None else {"keywords": ["month-end close"]}, **kw}
    (d / "agent.json").write_text(json.dumps(spec))
    return spec


def qualify_all(fit=80, reject=()):
    def q(leads):
        for lead in leads:
            if lead.first_name in reject:
                lead.fit_score = 20
                lead.reject("fit score 20 < 60")
            else:
                lead.fit_score = fit
    return q


def scout(cdir, client, at=MON_10_NY, room=10, qualify=None, enrich=None, spec=None, accounts_json=None):
    root = cdir.parent.parent
    if accounts_json is not None:
        (root / "linkedin" / "accounts.json").write_text(json.dumps(accounts_json))
    book = li.AccountBook(root)
    accs = li.accounts(root)
    spec = spec or json.loads((cdir / "agent.json").read_text())
    s = sg.Scout(campaign_dir=cdir, spec=spec, client=client, book=book, accounts=accs, at=at,
                 known=sg.Known.build(root), room=room, qualify=qualify or qualify_all(), enrich=enrich)
    r = s.run()
    book.save()
    return r


def keyword_world():
    u = SignalUnipile()
    u.posts["month-end close"] = [post("p1", user("acme-page", "Acme", "", kind="organization"))]
    u.comments["p1"] = [[comment(user("cara-cfo", "Cara Diaz", "CFO at Initech"))]]
    u.reactions["p1"] = [[reaction(user("vic-vp", "Vic Ng", "VP Finance | Hooli")),
                          reaction(user("stu", "Stu Dent", "Student at State U"))]]
    u.profiles = {"cara": profile("cara-cfo", "Cara Diaz", "Chief Financial Officer CFO", "Initech"),
                  "vic": profile("vic-vp", "Vic Ng", "VP Finance", "Hooli")}
    return u


# --------------------------------------------------------------------------- the five groups
def test_keyword_engagement_becomes_leads_with_their_signal(cdir):
    u = keyword_world()
    r = scout(cdir, u)
    leads = {x.first_name: x for x in LeadStore(cdir).load()}
    assert set(leads) == {"Cara", "Vic"} and r.added == 2
    cara = leads["Cara"]
    assert cara.source == "signal" and cara.status == "qualified" and cara.company_name == "Initech"
    assert cara.signal["group"] == "keywords" and cara.signal["action"] == "commented"
    assert cara.signal["text"] == "Commented on a post about month-end close"
    assert cara.signal["url"].endswith("/p1") and cara.signal["at"]
    assert leads["Vic"].signal["action"] == "reacted"
    assert sg.opener(cara.signal) == "Saw your comment on a post about month-end close."
    assert "secret words" not in json.dumps(cara.model_dump())          # never the post's own words
    # the search: newest posts from the past week
    first = u.calls[0]
    assert first[0] == "search_posts" and first[2]["sort_by"] == "DATE" and first[2]["date_posted"] == "PAST_WEEK"
    # the student never got a profile read; the organization author is not a person
    assert ("user_profile", "ACostu") not in u.calls
    rows = [json.loads(x) for x in (cdir / sg.FOUND).read_text().splitlines()]
    assert {x["status"] for x in rows} == {"added"} and rows[0]["person"]["linkedin_url"]
    st = json.loads((cdir / sg.STATE).read_text())
    assert st["totals"]["keywords"]["added"] == 2 and st["searches_today"]["date"] == "2026-12-14"
    assert st["searches_today"]["count"] == 3                     # 1 search + 1 page of comments + 1 of reactions
    act = [json.loads(x) for x in (cdir / "activity.jsonl").read_text().splitlines()]
    assert act[-1]["kind"] == "leads_found" and act[-1]["title"] == "2 new leads found"
    assert act[-1]["detail"] == "From signals: 2 keyword engagement" and act[-1]["count"] == 2
    book = json.loads((cdir.parent.parent / "linkedin" / "state.json").read_text())
    assert book["acc_1"]["searches_today"] == 3 and book["acc_1"]["profiles_today"] == 2


def test_competitor_engagement_leaves_out_its_own_people(cdir):
    write(cdir, {"competitors": ["https://www.linkedin.com/company/rival-inc/"]})
    u = SignalUnipile()
    u.companies = [{"id": "777", "display_name": "Rival", "public_identifier": "rival-inc"}]
    u.posts["777"] = [post("p9", user("rival", "Rival", "", kind="organization"))]
    u.comments["p9"] = [[comment(user("own", "Owen Rival", "CFO at Rival")),
                         comment(user("cara-cfo", "Cara Diaz", "CFO at Initech"))]]
    u.profiles = {"cara": profile("cara-cfo", "Cara Diaz", "CFO", "Initech")}
    scout(cdir, u)
    leads = LeadStore(cdir).load()
    assert [x.first_name for x in leads] == ["Cara"]
    assert leads[0].signal["text"] == "Commented on a post by Rival (competitor)"
    assert sg.opener(leads[0].signal) == "Saw your comment on Rival's recent post."
    assert ("search_companies", "rival inc") in u.calls and u.calls[1][:2] == ("user_posts", "777")
    # the company is remembered: tomorrow no second company search
    scout(cdir, u, at=MON_10_NY + timedelta(days=1))
    assert sum(1 for c in u.calls if c[0] == "search_companies") == 1


def test_expert_engagement_from_a_profile_url(cdir):
    write(cdir, {"experts": ["https://www.linkedin.com/in/jane-expert/"]})
    u = SignalUnipile()
    u.profiles = {"jane": profile("jane-expert", "Jane Expert", "Author", "Self"),
                  "vic": profile("vic-vp", "Vic Ng", "VP Finance", "Hooli")}
    u.posts["ACojane-expert"] = [post("p5", user("jane-expert", "Jane Expert", "Author"))]
    u.reactions["p5"] = [[reaction(user("vic-vp", "Vic Ng", "VP Finance at Hooli"))]]
    scout(cdir, u)
    lead = LeadStore(cdir).load()[0]
    assert lead.first_name == "Vic" and lead.signal["text"] == "Reacted to a post by Jane Expert"
    assert sg.opener(lead.signal) == "Saw you reacted to Jane Expert's recent post."


def test_hiring_companies_then_the_icp_titles_there(cdir):
    write(cdir, {"hiring_roles": ["Controller"]})
    u = SignalUnipile()
    u.jobs = [{"object": "JobSearchResult", "id": "j1", "title": "Senior Controller",
               "url": "https://www.linkedin.com/jobs/view/j1", "company": {"id": "555", "name": "Initech"}}]
    u.people = [{"object": "PeopleSearchResult", "id": "ACocara-cfo", "public_identifier": "cara-cfo",
                 "display_name": "Cara Diaz", "headline": "CFO", "location": "Austin, Texas, United States",
                 "profile_url": "https://www.linkedin.com/in/cara-cfo"}]
    u.profiles = {"cara": profile("cara-cfo", "Cara Diaz", "CFO", "Initech")}
    scout(cdir, u)
    lead = LeadStore(cdir).load()[0]
    assert lead.signal["group"] == "hiring_roles" and lead.signal["text"] == "Initech is hiring: Senior Controller"
    assert sg.opener(lead.signal) == "Saw that Initech is hiring for the Senior Controller role."
    jobs = next(c for c in u.calls if c[0] == "search_jobs")
    assert jobs[1] == "Controller" and jobs[2]["location"] == ["103644278"] and jobs[2]["date_posted"] == "PAST_WEEK"
    people = next(c for c in u.calls if c[0] == "search_people")[1]
    assert people["current_company"] == ["555"] and people["title"] == "CFO OR VP Finance"


def test_job_changes_need_sales_navigator(cdir):
    write(cdir, {"job_changes": ["CFO"]})
    u = SignalUnipile()
    scout(cdir, u)
    st = json.loads((cdir / sg.STATE).read_text())
    assert "Sales Navigator" in st["unavailable"]["job_changes"]
    assert not any(c[0] == "sales_search_people" for c in u.calls)      # no fake data, no call
    act = [json.loads(x) for x in (cdir / "activity.jsonl").read_text().splitlines()]
    assert any(a["kind"] == "signal_unavailable" for a in act)
    # with Sales Navigator: the changed-jobs filter with the titles
    u.products = {"linkedin_sales_navigator": "running"}
    u.sales = [{"object": "PeopleSearchResult", "id": "ACocara-cfo", "public_identifier": "cara-cfo",
                "display_name": "Cara Diaz", "headline": "CFO at Initech", "location": "Austin, Texas, United States"}]
    u.profiles = {"cara": profile("cara-cfo", "Cara Diaz", "CFO", "Initech")}
    scout(cdir, u, at=MON_10_NY + timedelta(days=1))
    call = next(c for c in u.calls if c[0] == "sales_search_people")[1]
    assert call["changed_jobs"] is True and call["titles"] == ["CFO"]
    lead = LeadStore(cdir).load()[0]
    assert sg.opener(lead.signal) == "Saw you recently started a new role at Initech."
    assert "job_changes" not in json.loads((cdir / sg.STATE).read_text())["unavailable"]


def test_hiring_without_titles_is_unavailable_with_a_reason(cdir):
    spec = write(cdir, {"hiring_roles": ["Controller"]}, icp={**ICP, "job_titles": [], "seniority": []})
    u = SignalUnipile()
    scout(cdir, u, spec=spec)
    assert "job titles" in json.loads((cdir / sg.STATE).read_text())["unavailable"]["hiring_roles"]
    assert u.calls == []


# --------------------------------------------------------------------------- budget and safety
def test_the_daily_search_budget_is_shared_by_every_agent_on_the_account(cdir):
    other = cdir.parent / "second-agent"
    other.mkdir()
    write(other)
    u = keyword_world()
    u.comments["p1"] = [[comment(user("cara-cfo", "Cara Diaz", "CFO at Initech"))]] * 3
    accounts = [{"account_id": "acc_1", "name": "Dana", "timezone": "America/New_York", "daily_searches": 2}]
    scout(cdir, u, accounts_json=accounts)
    r2 = scout(other, u, accounts_json=accounts)
    searches = [c for c in u.calls if c[0] != "user_profile"]
    assert len(searches) == 2 and not r2.ran                  # the second agent waits for tomorrow
    st = json.loads((cdir / sg.STATE).read_text())
    pending = st["cursors"]["posts"]
    assert pending and pending[0]["comments"] == "1"            # resumable: the next page's cursor is kept
    u.calls.clear()
    scout(cdir, u, at=MON_10_NY + timedelta(days=1), accounts_json=accounts)
    assert ("post_comments", "p1", "1") in u.calls             # tomorrow it carries on where it stopped


def test_pages_per_post_are_capped(cdir):
    u = keyword_world()
    u.comments["p1"] = [[comment(user(f"x{i}", "X Y", "Chef"))] for i in range(5)]
    scout(cdir, u)
    assert sum(1 for c in u.calls if c[0] == "post_comments") == sg.PAGES_PER_POST


def test_rate_limiter_stops_the_account_for_the_run(cdir):
    u = keyword_world()
    u.fail = Throttled("429", 30)
    r = scout(cdir, u)
    assert len(u.calls) == 1 and "rate limiter" in r.stopped
    book = json.loads((cdir.parent.parent / "linkedin" / "state.json").read_text())
    assert book["acc_1"]["status"] == "ok"                     # no pause for Unipile's own limiter


def test_push_back_pauses_the_account(cdir):
    u = keyword_world()
    u.fail = PushBack("provider/restricted")
    scout(cdir, u)
    book = json.loads((cdir.parent.parent / "linkedin" / "state.json").read_text())
    assert book["acc_1"]["status"] == "paused" and len(u.calls) == 1


def test_once_a_day(cdir):
    u = keyword_world()
    assert scout(cdir, u).ran
    n = len(u.calls)
    assert not scout(cdir, u, at=MON_10_NY + timedelta(hours=2)).ran and len(u.calls) == n
    assert scout(cdir, u, at=MON_10_NY + timedelta(days=1)).ran


def test_outside_working_hours_waits(cdir):
    u = keyword_world()
    r = scout(cdir, u, at=MON_10_NY.replace(hour=3))          # 22:00 in New York
    assert not r.ran and u.calls == [] and not (cdir / sg.STATE).exists()


def test_dedupe_across_campaigns_never_contact_and_rejections(cdir):
    root = cdir.parent.parent
    other = root / "campaigns" / "older"
    other.mkdir()
    LeadStore(other).save([Lead(key="apollo:1", source="apollo", source_id="1", first_name="Cara", last_name="Diaz",
                                linkedin_url="https://www.linkedin.com/in/cara-cfo/", company_name="Initech")])
    write(cdir, preview={"kept": [], "rejected": [{"lead": {"name": "Vic Ng", "company": "Hooli",
                                                             "linkedin_url": "https://www.linkedin.com/in/vic-vp"},
                                                    "reason": "not now"}]})
    u = keyword_world()
    r = scout(cdir, u)
    assert r.added == 0 and LeadStore(cdir).load() == []
    rows = {json.loads(x)["person"]["name"]: json.loads(x) for x in (cdir / sg.FOUND).read_text().splitlines()}
    assert rows["Cara Diaz"]["reason"] == "already a lead in older"
    assert rows["Vic Ng"]["reason"].startswith("rejected by you")
    assert not any(c[0] == "user_profile" for c in u.calls)    # no profile read for people already known


def test_qualifier_rejects_are_logged_not_kept(cdir):
    u = keyword_world()
    scout(cdir, u, qualify=qualify_all(reject=("Vic",)))
    assert [x.first_name for x in LeadStore(cdir).load()] == ["Cara"]
    rows = [json.loads(x) for x in (cdir / sg.FOUND).read_text().splitlines()]
    vic = next(x for x in rows if x["person"]["name"] == "Vic Ng")
    assert vic["status"] == "skipped" and vic["fit"] == 20 and vic["reason"].startswith("fit score")


def test_company_size_from_the_profile_is_checked_before_scoring(cdir):
    u = keyword_world()
    u.profiles["vic"] = profile("vic-vp", "Vic Ng", "VP Finance", "Hooli", size=(10001, 50000))
    seen = []
    scout(cdir, u, qualify=lambda leads: (seen.extend(x.first_name for x in leads), qualify_all()(leads)))
    assert seen == ["Cara"]


def test_email_agents_look_up_emails(cdir):
    write(cdir, channels="email")
    u = keyword_world()
    got = []

    def enrich(leads):
        got.extend(leads)
        for lead in leads:
            lead.email, lead.status = f"{lead.first_name.lower()}@initech.com", "verified"
    scout(cdir, u, enrich=enrich)
    assert {x.first_name for x in got} == {"Cara", "Vic"}
    assert {x.status for x in LeadStore(cdir).load()} == {"verified"}


def test_room_limits_what_is_added(cdir):
    u = keyword_world()
    r = scout(cdir, u, room=1)
    assert r.added == 1 and [x.first_name for x in LeadStore(cdir).load()] == ["Cara"]   # comment beats reaction
    st = json.loads((cdir / sg.STATE).read_text())
    assert [b["person"]["name"] for b in st["backlog"]] == ["Vic Ng"]                  # tomorrow, no new search


def test_all_signal_items_are_read_and_rotated():
    spec = {"signals": {"keywords": [f"k{i}" for i in range(20)]}}
    assert len(sg.configured(spec)["keywords"]) == 20          # older agents may have more than the app's 15


# --------------------------------------------------------------------------- the autopilot step
def agent_client(settings, brain, general_icp, campaign_icp, **agent):
    s = ClientStore(settings.data_dir, "northwind")
    for doc, model in (("brain", brain), ("general_icp", general_icp)):
        s.save(doc, model)
        s.approve(doc, by="lead")
    d = s.dir / "campaigns" / "signals-agent"
    d.mkdir(parents=True)
    (d / "brief.yaml").write_text(json.dumps({"name": "Signals", "goal": "g", "offer_or_lead_magnet": "o",
                                              "cta_type": "interest_check"}))
    write(d, **agent)
    s.save("campaign_icp", campaign_icp, campaign="signals-agent")
    s.approve("campaign_icp", campaign="signals-agent", by="wizard")
    (s.dir / "linkedin").mkdir(exist_ok=True)
    (s.dir / "linkedin" / "accounts.json").write_text(json.dumps(
        [{"account_id": "acc_1", "name": "Dana", "timezone": "America/New_York"}]))
    return s, d


def assessments(*keys, score=100):
    return Assessments(assessments=[LeadAssessment(lead_key=k, score=score, criteria_met=["Multi-entity"],
                                                   criteria_unknown=[], disqualifier_hit="", reason="fits")
                                    for k in keys])


def test_autopilot_step_runs_the_scout_with_the_qualifier(settings, brain, general_icp, campaign_icp):
    s, d = agent_client(settings, brain, general_icp, campaign_icp)
    llm = FakeLLM({"Assessments": [assessments("signal:cara-cfo", "signal:vic-vp")]})
    ap = Autopilot(make_pipe(s, settings, llm), cfg(), wallclock=lambda: MON_10_NY)
    ap.linkedin_client = keyword_world()
    ap.signals()
    leads = LeadStore(d).load()
    assert {x.first_name for x in leads} == {"Cara", "Vic"} and all(x.fit_score == 100 for x in leads)
    assert any("signals found 2 new leads" in a for a in ap.report.actions)
    assert llm.calls[0][0] == "Assessments"
    from gtm.agentspec import stats
    assert stats(s.dir, "signals-agent")["signals"]["keywords"]["added"] == 2


def test_autopilot_step_looks_up_emails_for_email_agents(settings, brain, general_icp, campaign_icp):
    s, d = agent_client(settings, brain, general_icp, campaign_icp, channels="email")
    llm = FakeLLM({"Assessments": [assessments("signal:cara-cfo", "signal:vic-vp")]})
    enricher = FakeEnricher({"signal:cara-cfo": "cara@initech.com"})
    ap = Autopilot(make_pipe(s, settings, llm, enricher=enricher), cfg(), wallclock=lambda: MON_10_NY)
    ap.linkedin_client = keyword_world()
    ap.signals()
    by = {x.first_name: x for x in LeadStore(d).load()}
    assert by["Cara"].email == "cara@initech.com" and by["Cara"].status == "verified"
    assert by["Vic"].status == "no_email"


def test_sourcing_off_does_nothing(settings, brain, general_icp, campaign_icp):
    s, d = agent_client(settings, brain, general_icp, campaign_icp, sourcing="off")
    ap = Autopilot(make_pipe(s, settings, FakeLLM({})), cfg(), wallclock=lambda: MON_10_NY)
    ap.linkedin_client = u = keyword_world()
    ap.signals()
    assert u.calls == [] and not (d / sg.STATE).exists() and LeadStore(d).load() == []


def test_agents_without_signals_are_left_alone(settings, brain, general_icp, campaign_icp):
    s, d = agent_client(settings, brain, general_icp, campaign_icp, signals={}, source={"kind": "website"})
    ap = Autopilot(make_pipe(s, settings, FakeLLM({})), cfg(), wallclock=lambda: MON_10_NY)
    ap.linkedin_client = u = keyword_world()
    ap.signals()
    assert u.calls == []


# --------------------------------------------------------------------------- the first message
def signal_lead() -> Lead:
    return Lead(key="signal:cara-cfo", source="signal", source_id="ACocara-cfo", first_name="Cara",
                company_name="Initech", linkedin_url="https://www.linkedin.com/in/cara-cfo",
                signal={"group": "keywords", "action": "commented", "topic": "month-end close",
                        "text": "Commented on a post about month-end close", "url": "https://x/p1", "at": "now"})


def test_copywriter_prompts_open_with_the_signal(brain, campaign_icp, brief, settings):
    llm = FakeLLM({"Sequence": [make_sequence()], "LinkedInCopy": [LinkedInCopy(
        invite_note="", message_1="m", message_2="", extra_messages=[], claims=[], notes_for_reviewer="")] * 2})
    write_sequence(llm, settings, brain, campaign_icp, brief, signals=True)
    write_linkedin(llm, settings, brain, campaign_icp, brief, None, signals=True)
    write_linkedin(llm, settings, brain, campaign_icp, brief, None)
    assert "{{signal_line}}" in llm.calls[0][1] and "{{signal_line}}" in llm.calls[1][1]
    assert "do not know what any post said" in llm.calls[1][1]
    assert "{{signal_line}}" not in llm.calls[2][1]


def test_personalizer_gets_the_signal_as_a_true_fact(settings, campaign_icp):
    llm = FakeLLM({"Personalization": [Personalization(leads=[])]})
    personalize(llm, settings, [signal_lead()], "notes", make_sequence().personalization_variables, campaign_icp)
    prompt = llm.calls[0][1]
    assert "Commented on a post about month-end close" in prompt
    assert "Saw your comment on a post about month-end close." in prompt and "do not repeat it" in prompt


def test_signal_line_is_filled_on_linkedin_and_email(brain):
    lead = signal_lead()
    text = li.render("{{signal_line}}\n\nHi {{first_name}}, quick question.", lead, "Dana", {})
    assert text == "Saw your comment on a post about month-end close.\n\nHi Cara, quick question."
    plain = lead.model_copy(update={"signal": None})
    assert li.render("{{signal_line}}\n\nHi {{first_name}}, quick question.", plain, "Dana", {}) == \
        "Hi Cara, quick question."
    assert lead_payload(lead, "Dana")["custom_variables"]["signal_line"].startswith("Saw your comment")
    seq = make_sequence()
    seq.variants[0].steps[0].body = "{{signal_line}}\n\n" + seq.variants[0].steps[0].body
    assert "signal_line" not in required_variables(seq)        # may be empty for a lead without a signal
    copy = LinkedInCopy(invite_note="{{signal_line}} Glad to connect.", message_1="{{signal_line}} Hi {{first_name}}.",
                        message_2="", extra_messages=[], claims=[], notes_for_reviewer="")
    assert not [i for i in check_linkedin(copy, brain=brain) if i.code == "unknown-variable"]


def test_linkedin_only_leads_are_keyed_without_an_email():
    assert contact_key(signal_lead()) == "li:cara-cfo"
    assert contact_key(signal_lead().model_copy(update={"email": "Cara@Initech.com"})) == "cara@initech.com"


def test_unipile_products_reads_sales_navigator():
    acc = {"metadata": {"products_connection_status": {"linkedin_classic": "running",
                                                         "linkedin_sales_navigator": "running"}}}
    assert "linkedin_sales_navigator" in Unipile.products(acc) and Unipile.products({}) == set()


def test_reports_count_signals(cdir):
    scout(cdir, keyword_world())
    c = sg.counts(cdir.parent.parent, MON_10_NY - timedelta(days=1))
    assert c["added"] == 2 and sg.summary(c) == "Signals: 2 people checked, 2 added (2 keyword engagement)."


def test_unipile_signal_requests_match_the_v2_spec():
    import httpx2 as httpx
    seen = []

    def handler(req):
        seen.append((req.method, req.url.path, list(req.url.params.multi_items()),
                     json.loads(req.content) if req.content else None))
        if req.url.path.endswith("/linkedin/search/parameters"):
            return httpx.Response(200, json={"data": [{"id": "103644278", "name": "United States"}]})
        return httpx.Response(200, json={"data": [{"id": "x"}], "next_cursor": "c2"})
    u = Unipile("k", http=httpx.Client(transport=httpx.MockTransport(handler)))
    items, cursor = sg.page(u.search_posts("acc_1", "close", posted_by_company=["9"], limit=5))
    assert items == [{"id": "x"}] and cursor == "c2"
    assert seen[-1][:2] == ("POST", "/v2/acc_1/linkedin/search/posts") and ("limit", "5") in seen[-1][2]
    assert seen[-1][3] == {"sort_by": "DATE", "keywords": "close", "date_posted": "PAST_WEEK",
                           "posted_by": {"company": ["9"]}}
    u.post_reactions("acc_1", "p1", cursor="c2")
    assert seen[-1][:2] == ("GET", "/v2/acc_1/posts/p1/reactions")
    assert ("cursor", "c2") in seen[-1][2] and ("limit", "50") in seen[-1][2]
    u.post_comments("acc_1", "p1")
    assert seen[-1][1].endswith("/posts/p1/comments") and ("sort_by", "MOST_RECENT") in seen[-1][2]
    u.user_posts("acc_1", "777")
    assert seen[-1][:2] == ("GET", "/v2/acc_1/users/777/posts")
    u.user_profile("acc_1", "cara")
    assert ("with_sections", "linkedin_experience_preview") in seen[-1][2]
    u.search_companies("acc_1", "rival")
    assert seen[-1][1].endswith("/linkedin/search/companies") and seen[-1][3] == {"keywords": "rival"}
    u.search_people("acc_1", title="CFO OR VP Finance", current_company=["555"], location=["1"])
    assert seen[-1][3] == {"advanced_keywords": {"title": "CFO OR VP Finance"}, "current_company": ["555"],
                           "location": ["1"]}
    u.search_jobs("acc_1", "Controller", location=["1"])
    assert seen[-1][1].endswith("/linkedin/search/jobs") and seen[-1][3] == {
        "keywords": "Controller", "sort_by": "DATE", "date_posted": "PAST_WEEK", "location": ["1"]}
    assert u.search_parameters("acc_1", "LOCATION", "United States")[0]["id"] == "103644278"
    assert ("type", "LOCATION") in seen[-1][2]
    u.sales_search_people("acc_1", titles=["CFO"])
    assert seen[-1][1].endswith("/linkedin/sales-navigator/search/people")
    assert seen[-1][3] == {"changed_jobs": True, "current_job_title": {"include": ["CFO"]}}
