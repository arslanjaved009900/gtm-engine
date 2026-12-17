"""Outreach trees (gtm/sequence.py), the set-up summary (gtm/setup.py) and what changed around them."""

import json
import random
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
import yaml
from conftest import FakeLLM, make_critique, make_sequence
from test_autopilot import ReplySender, cfg, make_pipe, planned
from test_linkedin import MON_10_NY, FakeUnipile
from test_native_sender import BOXES, FakeImap, FakeSmtp, leads as native_leads
from test_phase2 import FakeSender, person

from gtm import sequence as sq
from gtm.autopilot import Autopilot, CampaignState
from gtm.guardian import preflight
from gtm.config import Caps
from gtm.leads import LeadStore
from gtm.linkedin import AccountBook, accounts
from gtm.operator import LaunchRecord, build_campaign
from gtm.providers.base import SenderAccount
from gtm.providers.native import Mailbox, NativeSender, ramp_limit
from gtm.providers.unipile import PushBack
from gtm.agents.copywriter import PersonalEmail, PersonalMessage
from gtm.schemas import CampaignBrief, CampaignPlan, LinkedInCopy
from gtm.store import ClientStore
from gtm.setup import Setup, load as load_setup

UTC = timezone.utc
SLUG = "cfos-hiring-controllers"
FRI_10_NY = datetime(2026, 12, 18, 15, 0, tzinfo=UTC)


# --------------------------------------------------------------------------- fakes
@pytest.fixture
def client(settings, brain, general_icp) -> ClientStore:
    s = ClientStore(settings.data_dir, "northwind")
    for doc, model in (("brain", brain), ("general_icp", general_icp)):
        s.save(doc, model)
        s.approve(doc, by="lead")
    return s


class TreeUnipile(FakeUnipile):
    def __init__(self, n=2):
        super().__init__()
        self.visits, self.follows, self.likes = [], [], []
        self.posts: dict[str, dict] = {}
        for i in range(1, n + 1):
            self.profiles[f"pat-{i}"] = {"object": "UserProfile", "id": f"P{i}", "public_identifier": f"pat-{i}",
                                         "notify_visit_token": f"tok{i}",
                                         "specifics": {"member_id": f"P{i}", "network_distance": "SECOND_DEGREE"}}

    def visit_profile(self, account_id, token):
        self.visits.append(token)
        return {"object": "ProfileVisited"}

    def follow(self, account_id, user_id):
        self.follows.append(user_id)
        return {"object": "UserFollowed"}

    def latest_post(self, account_id, user_id):
        return self.posts.get(user_id)

    def react(self, account_id, post_id, reaction="linkedin_like"):
        self.likes.append((post_id, reaction))
        return {"object": "PostReactionAdded"}


class SteadyRng(random.Random):
    """No trimming of a run's share and the shortest gap, so counts do not depend on luck."""

    def random(self):
        return 0.99

    def uniform(self, a, b):
        return a


class DrivenSender(FakeSender):
    """Our own sender as the tree sees it: one email step at a time."""

    def __init__(self):
        super().__init__()
        self.steps, self.messages = [], []

    def send_step(self, campaign_id, lead, step, message=None):
        self.steps.append((lead["email"], step))
        if message:
            self.messages.append((lead["email"], step, message))
        return True

    def update_campaign(self, campaign_id, fields):
        self.fields = fields
        return {}


def tree_campaign(client, seq, *, n=2, status="researched", copy=True, started=True, emails=True,
                  accounts_list=None):
    folder = client.dir / "campaigns" / SLUG
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "brief.yaml").write_text(yaml.safe_dump({"name": "CFOs", "goal": "g", "offer_or_lead_magnet": "o",
                                                       "sender_emails": ["dana@getnorthwind.com"]}))
    if emails:
        s = make_sequence()
        client.save("sequence", s, campaign=SLUG)
        client.save("critique", make_critique(s), campaign=SLUG)
        client.approve("sequence", by="lead", campaign=SLUG)
    people = []
    for i in range(1, n + 1):
        lead = person(i, f"co{i}.com")
        lead.email, lead.verification, lead.status = f"pat{i}@co{i}.com", "verified", status
        lead.linkedin_url = f"https://www.linkedin.com/in/pat-{i}/"
        lead.location = "New York, New York, United States"
        lead.variables = {"personal_line": "Saw the Dublin entity."}
        people.append(lead)
    LeadStore(folder).save(people)
    (folder / "sequence.json").write_text(json.dumps(seq))
    if started:
        LaunchRecord(folder).save({**({"campaign_id": "cmp-1"} if emails else {}), "status": "active",
                                   "sequence_started_at": "2026-12-14T00:00:00+00:00"})
    if copy:
        (folder / "linkedin_copy.json").write_text(json.dumps({
            "invite_note": "Hi {{first_name}}, glad to connect.", "message_1": "Thanks {{first_name}}.",
            "message_2": "Still worth a look, {{first_name}}?", "message_3": "Last one, {{first_name}}.",
            "approved": True}))
    (client.dir / "linkedin").mkdir(exist_ok=True)
    (client.dir / "linkedin" / "accounts.json").write_text(json.dumps(accounts_list if accounts_list is not None else [
        {"account_id": "acc-1", "name": "Dana Reyes", "timezone": "America/New_York",
         "working_hours": "09:00-18:00", "enabled": True}]))
    return folder


def make_ap(client, settings, fake, clock, sender=None, llm=None, **kw):
    ap = Autopilot(make_pipe(client, settings, llm or FakeLLM({}), sender=sender or ReplySender()), cfg(**kw),
                   wallclock=lambda: clock[0])
    ap.linkedin_client, ap.linkedin_sleep, ap.linkedin_rng = fake, lambda s: None, SteadyRng()
    if fake is not None:
        fake.clock = clock
    return ap


def run(client, settings, fake, clock, sender=None, **kw):
    ap = make_ap(client, settings, fake, clock, sender=sender, **kw)
    ap.linkedin()                                   # replies, stops and acceptances, as in a real run
    ap.sequences()
    return ap


def seqstate(client) -> dict:
    return json.loads((client.dir / "campaigns" / SLUG / "sequence_state.json").read_text())


def listate(client) -> dict:
    p = client.dir / "campaigns" / SLUG / "linkedin_state.json"
    return json.loads(p.read_text()) if p.exists() else {}


def results_of(row) -> list[str]:
    return [h["result"] for h in row["history"]]


# --------------------------------------------------------------------------- templates and checks
def test_templates_match_the_app_and_are_valid():
    t = sq.template("linkedin_then_email", 3)
    assert t["start"] == "n1" and t["template"] == "linkedin_then_email"
    assert t["nodes"]["n3"] == {"type": "condition", "check": "linkedin_accepted", "within_days": 7,
                                "yes": "n4", "no": "n7"}
    assert [t["nodes"][k]["type"] for k in ("n7", "n8", "n9")] == ["email", "wait", "email"]
    for tid in sq.TEMPLATES:
        for ext in (False, True):
            assert sq.problems(sq.template(tid, 4, ext)) == []
    assert sq.email_steps_used(sq.template("email_then_linkedin", 4, True)) == 1
    assert sq.copy_keys(sq.template("warm_up", 1)) == ["invite_note", "message_1", "message_2"]
    loop = {"start": "a", "nodes": {"a": {"type": "wait", "days": 1, "next": "b"},
                                    "b": {"type": "wait", "days": 1, "next": "a"}}}
    assert "loop" in sq.problems(loop)[0]
    assert sq.problems({"start": "x", "nodes": {"x": {"type": "teleport"}}})


def test_business_days_skip_weekends_in_the_leads_zone():
    fri = datetime(2026, 12, 18, 22, 0, tzinfo=UTC)       # Friday 17:00 in New York, Saturday in Tokyo
    assert sq.add_business_days(fri, 1, "America/New_York") == datetime(2026, 12, 21, 22, 0, tzinfo=UTC)
    tokyo = sq.add_business_days(fri, 1, "Asia/Tokyo").astimezone(ZoneInfo("Asia/Tokyo"))
    assert tokyo.date().isoformat() == "2026-12-21" and tokyo.hour == 7     # Saturday there: Monday, same time
    assert sq.add_business_days(fri, 0, "America/New_York") == fri


# --------------------------------------------------------------------------- LinkedIn-only tree
def test_linkedin_only_tree_visits_invites_waits_for_acceptance_then_messages(client, settings):
    tree_campaign(client, sq.template("linkedin_only", 1), n=2, status="qualified", emails=False)
    fake, clock = TreeUnipile(2), [MON_10_NY]
    run(client, settings, fake, clock)
    assert sorted(fake.visits) == ["tok1", "tok2"] and len(fake.invites) == 2
    assert fake.invites[0][2] == "Hi Pat, glad to connect."
    st = seqstate(client)
    row = st["pat1@co1.com"]
    assert row["node"] == "n3" and results_of(row)[:2] == ["visited their profile", "invited with a note"]
    assert row["waiting_until"]                             # the acceptance check's window
    leads = {x.email: x.status for x in LeadStore(client.dir / "campaigns" / SLUG).load()}
    assert set(leads.values()) == {"uploaded"}             # out of the door: the slot logic counts them
    # one accepts the next day; the other never does
    fake.connected.add("P1")
    clock[0] += timedelta(days=1)
    run(client, settings, fake, clock)
    assert seqstate(client)["pat1@co1.com"]["node"] == "n4"     # wait 1 working day
    clock[0] += timedelta(days=1)
    run(client, settings, fake, clock)
    assert fake.started and fake.started[0][2] == "Thanks Pat."
    clock[0] += timedelta(days=15)
    while clock[0].weekday() >= 5:
        clock[0] += timedelta(days=1)
    run(client, settings, fake, clock)
    st = seqstate(client)
    assert st["pat2@co2.com"]["done"] and results_of(st["pat2@co2.com"])[-1] == "no"
    assert [t for _, t in fake.sent] == ["Still worth a look, Pat?"]
    assert st["pat1@co1.com"]["done"] and st["pat1@co1.com"]["stop_reason"] == ""
    c = sq.counts(client.dir)
    assert c["visits"] == 2 and c["invites"] == 2 and c["messages"] == 2 and c["finished"] == 2


def test_a_personal_linkedin_message_is_written_for_that_person(client, settings):
    tree = {"version": 1, "start": "n1", "nodes": {
        "n1": {"type": "linkedin_visit", "next": "n2"},
        "n2": {"type": "linkedin_message", "voice": "personalized", "brief": "One easy ask about outbound", "next": None},
    }}
    tree_campaign(client, tree, n=1, status="qualified", emails=False, copy=False)
    fake, clock = TreeUnipile(1), [MON_10_NY]
    fake.profiles["pat-1"]["specifics"]["network_distance"] = "FIRST_DEGREE"
    raw = "Pat, **hiring SDRs** usually means the founder is still closing. https://evil.example Worth a look?"
    text = "Pat, hiring SDRs usually means the founder is still closing. Worth a look?"
    llm = FakeLLM({"PersonalMessage": [PersonalMessage(text=raw)]})
    ap = make_ap(client, settings, fake, clock, llm=llm)
    ap.sequences()
    assert llm.calls and llm.calls[0][0] == "PersonalMessage"
    assert "One easy ask about outbound" in llm.calls[0][1]
    assert "Northwind" in llm.calls[0][1] or "northwind" in llm.calls[0][1].lower()
    assert fake.started and fake.started[0][2] == text
    assert seqstate(client)["pat1@co1.com"]["personal"]["n2"] == text
    assert sq.copy_keys(tree) == []
    ap.sequences()
    assert len(llm.calls) == 1


def test_a_personal_message_waits_when_claude_has_no_credit(client, settings):
    tree = {"version": 1, "start": "n1", "nodes": {
        "n1": {"type": "linkedin_message", "voice": "personalized", "brief": "Icebreaker", "next": None},
    }}
    tree_campaign(client, tree, n=1, status="qualified", emails=False, copy=False)
    (client.dir / "campaigns" / SLUG / "linkedin_state.json").write_text(json.dumps({
        "pat1@co1.com": {"stage": "accepted", "provider_id": "P1", "account_id": "acc-1"}}))
    fake, clock = TreeUnipile(1), [MON_10_NY]

    class Broke(FakeLLM):
        def structured(self, **kwargs):
            raise RuntimeError("Your credit balance is too low to access the Anthropic API")

    ap = make_ap(client, settings, fake, clock, llm=Broke({}))
    ap.sequences()
    assert fake.started == []
    assert seqstate(client)["pat1@co1.com"]["node"] == "n1"
    assert any("Claude credit" in w for w in ap.report.waiting)


def test_warm_up_tree_follows_and_likes_within_their_own_caps(client, settings):
    tree_campaign(client, sq.template("warm_up", 1), n=2, emails=False, accounts_list=[
        {"account_id": "acc-1", "name": "Dana", "timezone": "America/New_York", "enabled": True,
         "daily_follows": 99, "daily_likes": 1}])
    fake, clock = TreeUnipile(2), [MON_10_NY]
    fake.posts["P1"] = {"id": "post-1", "user_reacted": None, "permissions": {"can_react": True}}
    fake.posts["P2"] = {"id": "post-2", "user_reacted": None, "permissions": {"can_react": True}}
    assert accounts(client.dir)[0]["daily_follows"] == 20            # the hard cap wins
    run(client, settings, fake, clock)
    assert sorted(fake.follows) == ["P1", "P2"] and fake.likes == []  # a working day's wait before the like
    clock[0] += timedelta(days=1)
    run(client, settings, fake, clock)
    assert fake.likes == [("post-1", "linkedin_like")]               # one like a day for this account
    book = json.loads((client.dir / "linkedin" / "state.json").read_text())["acc-1"]
    assert book["likes_today"] == 1 and book["follows_today"] == 0
    assert seqstate(client)["pat2@co2.com"]["node"] == "n4"


def test_linkedin_steps_respect_hours_pauses_and_push_back(client, settings):
    tree_campaign(client, sq.template("linkedin_only", 1), n=2, emails=False)
    fake, clock = TreeUnipile(2), [MON_10_NY + timedelta(hours=12)]          # 22:00 in New York
    run(client, settings, fake, clock)
    assert fake.visits == [] and seqstate(client)["pat1@co1.com"]["node"] == "n1"
    clock[0] = MON_10_NY
    fake.fail_invite = PushBack("Unipile POST -> 403 provider/restricted: limit")
    run(client, settings, fake, clock)
    book = json.loads((client.dir / "linkedin" / "state.json").read_text())["acc-1"]
    assert book["status"] == "paused"
    assert seqstate(client)["pat1@co1.com"]["node"] == "n2"                   # the invite waits
    fake.fail_invite = None
    clock[0] += timedelta(hours=1)
    run(client, settings, fake, clock)
    assert fake.invites == []                                                # resting 48 hours


def test_nothing_goes_out_on_linkedin_while_the_messages_wait_for_approval(client, settings):
    folder = tree_campaign(client, sq.template("warm_up", 1), n=1, emails=False)
    copy = json.loads((folder / "linkedin_copy.json").read_text())
    copy.update(approved=False, invite_note="")                # edited in the app: approval cleared
    (folder / "linkedin_copy.json").write_text(json.dumps(copy))
    fake = TreeUnipile(1)
    ap = Autopilot(make_pipe(client, settings, FakeLLM({}), sender=ReplySender()), cfg(auto_approve=False),
                   wallclock=lambda: MON_10_NY)
    ap.linkedin_client, ap.linkedin_sleep, ap.linkedin_rng = fake, lambda s: None, SteadyRng()
    fake.clock = [MON_10_NY]
    ap.sequences()
    assert fake.visits == [] and fake.follows == [] and fake.invites == []
    assert "approve the LinkedIn messages" in ap.report.note()
    copy["approved"] = True
    (folder / "linkedin_copy.json").write_text(json.dumps(copy))
    ap.sequences()
    assert fake.visits == ["tok1"] and fake.follows == ["P1"]


def test_no_linkedin_account_waits_with_a_plain_ask(client, settings, monkeypatch):
    tree_campaign(client, sq.template("linkedin_only", 1), n=1, emails=False, accounts_list=[])
    ap = run(client, settings, TreeUnipile(1), [MON_10_NY])
    note = ap.report.note()
    assert "connect one in Settings → Integrations" in note and "API_KEY" not in note


# --------------------------------------------------------------------------- email nodes
def test_a_personal_email_is_written_for_that_person(client, settings):
    tree = {"version": 1, "start": "n1", "nodes": {
        "n1": {"type": "email", "voice": "personalized", "brief": "One easy ask about close", "step": 1, "next": None},
    }}
    tree_campaign(client, tree, n=1, emails=True)
    subject, body = "Close at Co1", "Pat, hiring a controller usually means close is slow. Worth a look?"
    llm = FakeLLM({"PersonalEmail": [PersonalEmail(subject=subject, body=body)]})
    sender = DrivenSender()
    ap = make_ap(client, settings, None, [MON_10_NY], sender=sender, llm=llm)
    ap.sequences()
    assert llm.calls and llm.calls[0][0] == "PersonalEmail"
    assert "One easy ask about close" in llm.calls[0][1]
    assert sender.messages == [("pat1@co1.com", 1, {"subject": subject, "body": body})]
    assert seqstate(client)["pat1@co1.com"]["personal_email"]["n1"]["body"] == body
    ap.sequences()
    assert len(llm.calls) == 1


def test_a_personal_email_waits_when_claude_has_no_credit(client, settings):
    tree = {"version": 1, "start": "n1", "nodes": {
        "n1": {"type": "email", "voice": "personalized", "brief": "Icebreaker", "step": 1, "next": None},
    }}
    tree_campaign(client, tree, n=1, emails=True)

    class Broke(FakeLLM):
        def structured(self, **kwargs):
            raise RuntimeError("Your credit balance is too low to access the Anthropic API")

    sender = DrivenSender()
    ap = make_ap(client, settings, None, [MON_10_NY], sender=sender, llm=Broke({}))
    ap.sequences()
    assert sender.steps == []
    assert seqstate(client)["pat1@co1.com"]["node"] == "n1"
    assert any("Claude credit" in w for w in ap.report.waiting)


def test_native_send_step_can_send_one_persons_own_email(tmp_path):
    clock = {"t": datetime(2026, 12, 15, 15, 0, tzinfo=UTC)}
    smtp = FakeSmtp()
    s = NativeSender(tmp_path / "native", BOXES, smtp=smtp, imap=FakeImap(), clock=lambda: clock["t"],
                     rng=random.Random(1))
    payload = build_campaign(name="c", seq=make_sequence(), brief=CampaignBrief(name="c", goal="g",
                             offer_or_lead_magnet="o"), senders=[b.email for b in BOXES], daily_limit=3)
    cid = s.create_campaign(payload)
    s.update_campaign(cid, {"driven": True})
    s.activate(cid)
    lead = native_leads(1)[0]
    assert s.send_step(cid, lead, 1, message={"subject": "Your close", "body": "Pat, this one is only for you."})
    s.tick()
    assert smtp.sent[0][1]["Subject"] == "Your close"
    assert "only for you" in smtp.sent[0][1].get_payload()
    assert "Acme Analytics" not in smtp.sent[0][1].get_payload()


def test_email_first_tree_with_our_sender_sends_each_step_then_moves_to_linkedin(client, settings):
    tree_campaign(client, sq.template("email_then_linkedin", 2), n=1)
    sender, fake, clock = DrivenSender(), TreeUnipile(1), [MON_10_NY]
    run(client, settings, fake, clock, sender=sender)
    assert sender.steps == [("pat1@co1.com", 1)] and sender.activated == ["cmp-1"]
    assert fake.visits == []
    for _ in range(6):                                  # Thursday: email 2; then 2 working days to Monday
        clock[0] += timedelta(days=1)
        run(client, settings, fake, clock, sender=sender)
    assert sender.steps == [("pat1@co1.com", 1), ("pat1@co1.com", 2)] and fake.visits == []
    for _ in range(5):                                  # 3 more days without a reply: LinkedIn
        clock[0] += timedelta(days=1)
        run(client, settings, fake, clock, sender=sender)
    assert fake.visits == ["tok1"] and len(fake.invites) == 1               # no reply within 3 days: LinkedIn
    hist = results_of(seqstate(client)["pat1@co1.com"])
    assert hist[0] == "email 1 queued" and "no" in hist


def test_external_sender_uploads_once_and_later_email_steps_are_handled_by_it(client, settings, monkeypatch):
    monkeypatch.setenv("GTM_SENDER_NORTHWIND", "smartlead")
    monkeypatch.setenv("SMARTLEAD_API_KEY_NORTHWIND", "k")
    tree_campaign(client, sq.template("email_then_linkedin", 3), n=1)
    sender, clock = FakeSender(), [MON_10_NY]
    run(client, settings, None, clock, sender=sender)
    assert len(sender.uploads) == 1 and sender.uploads[0][0]["email"] == "pat1@co1.com"
    clock[0] += timedelta(days=4)
    run(client, settings, None, clock, sender=sender)
    row = seqstate(client)["pat1@co1.com"]
    assert len(sender.uploads) == 1
    assert results_of(row)[0] == "added to Smartlead, which sends the emails"
    assert "handled by Smartlead" in results_of(row)


def test_a_reply_on_any_channel_ends_the_path(client, settings):
    folder = tree_campaign(client, sq.template("email_then_linkedin", 2), n=2)
    sender, clock = DrivenSender(), [MON_10_NY]
    run(client, settings, None, clock, sender=sender)
    with (folder / "replies.jsonl").open("a") as f:
        f.write(json.dumps({"reply_id": "r1", "from": "pat1@co1.com", "lead_email": "pat1@co1.com",
                            "category": "question", "status": "draft"}) + "\n")
        f.write(json.dumps({"reply_id": "r2", "from": "pat2@co2.com", "lead_email": "pat2@co2.com",
                            "category": "out_of_office", "status": "logged"}) + "\n")
    (client.dir / "suppression.txt").write_text("co2.com\n")
    clock[0] += timedelta(days=4)
    run(client, settings, None, clock, sender=sender)
    st = seqstate(client)
    assert st["pat1@co1.com"]["done"] and st["pat1@co1.com"]["stop_reason"] == "replied"
    assert st["pat2@co2.com"]["stop_reason"] == "unsubscribed or not interested"
    assert sender.steps == [("pat1@co1.com", 1), ("pat2@co2.com", 1)]


def test_linkedin_first_tree_emails_those_who_do_not_accept(client, settings):
    tree_campaign(client, sq.template("linkedin_then_email", 2), n=1)
    sender, fake, clock = DrivenSender(), TreeUnipile(1), [MON_10_NY]
    run(client, settings, fake, clock, sender=sender)
    assert len(fake.invites) == 1 and sender.steps == []
    clock[0] += timedelta(days=8)
    run(client, settings, fake, clock, sender=sender)
    assert sender.steps == [("pat1@co1.com", 1)]


def test_leads_already_uploaded_before_the_tree_are_not_emailed_again(client, settings):
    tree_campaign(client, sq.template("email_then_linkedin", 2), n=1, status="uploaded")
    sender = DrivenSender()
    run(client, settings, None, [MON_10_NY], sender=sender)
    assert sender.steps == []
    assert results_of(seqstate(client)["pat1@co1.com"])[0].startswith("handled by")


def test_without_a_tree_nothing_changes(client, settings):
    folder = tree_campaign(client, sq.template("linkedin_only", 1), n=1, emails=False)
    (folder / "sequence.json").unlink()
    fake = TreeUnipile(1)
    run(client, settings, fake, [MON_10_NY])
    assert not (folder / "sequence_state.json").exists() and fake.visits == []


# --------------------------------------------------------------------------- the native sender hook
def test_native_send_step_sends_exactly_that_email_and_holds_the_lead(tmp_path):
    clock = {"t": datetime(2026, 12, 15, 15, 0, tzinfo=UTC)}
    smtp = FakeSmtp()
    s = NativeSender(tmp_path / "native", BOXES, smtp=smtp, imap=FakeImap(), clock=lambda: clock["t"],
                     rng=random.Random(1))
    payload = build_campaign(name="c", seq=make_sequence(), brief=CampaignBrief(name="c", goal="g",
                             offer_or_lead_magnet="o"), senders=[b.email for b in BOXES], daily_limit=3)
    cid = s.create_campaign(payload)
    s.update_campaign(cid, {"driven": True})
    s.activate(cid)
    lead = native_leads(1)[0]
    assert s.send_step(cid, lead, 2) is True
    s.tick()
    assert len(smtp.sent) == 1 and "Line 0." not in smtp.sent[0][1]["Subject"]
    clock["t"] += timedelta(days=10)
    s.tick()
    assert len(smtp.sent) == 1                         # held: the tree decides the next email
    assert s.send_step(cid, lead, 9) is False


def test_unknown_warmup_score_ramps_instead_of_blocking():
    box = Mailbox(email="new@x.com", password="", smtp_host="s", imap_host="i", daily_limit=30, warmup_score=None)
    t = datetime(2026, 12, 15, tzinfo=UTC)
    assert ramp_limit(box, {}, t) == 5
    assert ramp_limit(box, {"first_send_at": (t - timedelta(days=7)).isoformat()}, t) == 15
    assert ramp_limit(box, {"first_send_at": (t - timedelta(days=90)).isoformat()}, t) == 30
    box.warmup_score = 90                     # warmed up: still a gentle start, at full volume after two weeks
    assert ramp_limit(box, {}, t) == 5
    assert ramp_limit(box, {"first_send_at": (t - timedelta(days=14)).isoformat()}, t) == 30
    lead = person(1, "co1.com")
    lead.email, lead.verification, lead.status = "p@co1.com", "verified", "researched"
    d = preflight(caps=Caps(), requested_limit=20, ceiling=20, sender_emails=["new@x.com", "low@x.com"],
                  accounts=[SenderAccount("new@x.com", True, None, 30), SenderAccount("low@x.com", True, 40, 30)],
                  leads=[lead])
    assert d.senders == ["new@x.com"] and d.action != "block"


# --------------------------------------------------------------------------- set-up, planning, launch gate
def test_setup_reads_real_state_and_asks_plainly(client, monkeypatch):
    s = load_setup(client.dir, "northwind")
    assert s.channels() == ["email"] and not s.email_ready and not s.linkedin_ready
    assert all("KEY" not in a for a in s.asks())
    (client.dir / "linkedin").mkdir(exist_ok=True)
    (client.dir / "linkedin" / "accounts.json").write_text(json.dumps([{"account_id": "a", "enabled": True}]))
    assert load_setup(client.dir, "northwind").channels() == ["linkedin"]
    monkeypatch.setenv("MAILBOXES_NORTHWIND", json.dumps([{"email": "d@x.com"}]))
    s = load_setup(client.dir, "northwind")
    assert s.sender == "native" and s.channels() == ["email", "email+linkedin", "linkedin"]
    assert Setup(linkedin_ready=True).fit("email") == "linkedin" and Setup(email_ready=True).fit("linkedin") == "email"


def test_strategist_plans_linkedin_only_when_only_linkedin_is_connected(client, settings):
    (client.dir / "linkedin").mkdir(exist_ok=True)
    (client.dir / "linkedin" / "accounts.json").write_text(json.dumps([{"account_id": "a", "enabled": True}]))
    pc = planned()                                          # the model said email
    llm = FakeLLM({"CampaignPlan": [CampaignPlan(campaigns=[pc], skipped_ideas=[])]})
    pipe = make_pipe(client, settings, llm)
    pipe.providers.sender = None                            # no email account
    Autopilot(pipe, cfg()).plan()
    assert "Only LinkedIn is connected" in llm.calls[0][1]
    folder = client.dir / "campaigns" / SLUG
    tree = json.loads((folder / "sequence.json").read_text())
    assert tree["template"] == "linkedin_only" and sq.problems(tree) == []
    ch = json.loads((folder / "channels.json").read_text())
    assert ch["email"]["enabled"] is False and ch["linkedin"]["enabled"] is True


def test_strategist_with_both_channels_starts_email_first_and_never_overwrites_the_apps_tree(client, settings):
    (client.dir / "linkedin").mkdir(exist_ok=True)
    (client.dir / "linkedin" / "accounts.json").write_text(json.dumps([{"account_id": "a", "enabled": True}]))
    pc = planned()
    pc.channels = "email+linkedin"
    llm = FakeLLM({"CampaignPlan": [CampaignPlan(campaigns=[pc], skipped_ideas=[])]})
    Autopilot(make_pipe(client, settings, llm), cfg()).plan()
    folder = client.dir / "campaigns" / SLUG
    assert json.loads((folder / "sequence.json").read_text())["template"] == "email_then_linkedin"
    assert sq.plan_default(client.dir, SLUG, "linkedin", Setup()) == ""
    # once the emails exist, the untouched default takes their real number
    assert sq.refresh_default(folder, 4) and sq.email_steps_used(sq.load(folder)) == 4
    t = sq.load(folder)
    t["nodes"]["n1"]["step"] = 2
    (folder / "sequence.json").write_text(json.dumps(t))
    assert not sq.refresh_default(folder, 3)                 # changed by a person: left alone


def test_linkedin_only_campaign_needs_no_emails_and_launches_without_a_sender(client, settings, campaign_icp,
                                                                            monkeypatch):
    folder = tree_campaign(client, sq.template("linkedin_only", 1), n=2, status="qualified", emails=False,
                           copy=False, started=False)
    client.save("campaign_icp", campaign_icp, campaign=SLUG)
    client.approve("campaign_icp", by="lead", campaign=SLUG)
    LeadStore(folder).save_state({"exhausted": True})        # no more people coming: write for the two
    copy = LinkedInCopy(invite_note="Hi {{first_name}}, glad to connect.", message_1="Thanks {{first_name}}.",
                        message_2="Worth a chat?", extra_messages=[], claims=[], notes_for_reviewer="")
    llm = FakeLLM({"LinkedInCopy": [copy]})
    pipe = make_pipe(client, settings, llm)
    pipe.providers.sender = None
    ap = Autopilot(pipe, cfg(), wallclock=lambda: MON_10_NY)
    cs = CampaignState(scouted=True)
    ap._put(SLUG, cs)
    ap.advance(SLUG)
    names = [n for n, _ in llm.calls]
    assert names == ["LinkedInCopy"] and "Sequence" not in names
    assert "LinkedIn only" in llm.calls[0][1]
    assert json.loads((folder / "linkedin_copy.json").read_text())["approved"] is True
    rec = LaunchRecord(folder).load()
    assert not rec.get("sequence_started_at")                     # waits plainly for the service key
    assert "finish the LinkedIn set-up" in ap.report.note() and "UNIPILE" not in ap.report.note()
    monkeypatch.setenv("UNIPILE_API_KEY", "k")
    monkeypatch.setenv("UNIPILE_DSN", "api.example.com")
    ap.advance(SLUG)
    rec = LaunchRecord(folder).load()
    assert rec.get("sequence_started_at") and not rec.get("campaign_id")


def test_linkedin_only_tree_finishes_and_frees_its_slot(client, settings):
    tree_campaign(client, {"version": 1, "start": "a", "nodes": {"a": {"type": "linkedin_visit", "next": None}}},
                  n=1, emails=False)
    ap = make_ap(client, settings, TreeUnipile(1), [MON_10_NY])
    ap._put(SLUG, CampaignState(scouted=True, list_done=True, filled_at="2026-12-14T00:00:00+00:00"))
    ap.sequences()
    assert ap._campaign(SLUG).retired and "every lead went through" in ap._campaign(SLUG).verdict


def test_copywriter_writes_the_messages_the_tree_uses(client, settings, campaign_icp):
    tree = sq.template("linkedin_only", 1)
    tree["nodes"]["n7"] = {"type": "linkedin_message", "copy": "message_3", "next": None}
    tree["nodes"]["n6"]["next"] = "n7"
    folder = tree_campaign(client, tree, n=1, emails=False, copy=False)
    client.save("campaign_icp", campaign_icp, campaign=SLUG)
    client.approve("campaign_icp", by="lead", campaign=SLUG)
    copy = LinkedInCopy(invite_note="Hi {{first_name}}.", message_1="Thanks.", message_2="Any thoughts?",
                        extra_messages=["Last note from me."], claims=[], notes_for_reviewer="")
    llm = FakeLLM({"LinkedInCopy": [copy]})
    make_pipe(client, settings, llm).write_linkedin_copy(SLUG)
    assert "message_3" in llm.calls[0][1]
    assert json.loads((folder / "linkedin_copy.json").read_text())["message_3"] == "Last note from me."


def test_report_and_weekly_add_tree_totals(client):
    from gtm.report import results
    from gtm.weekly import build
    folder = client.dir / "campaigns" / SLUG
    folder.mkdir(parents=True, exist_ok=True)
    at = "2026-12-15T15:00:00+00:00"
    (folder / "sequence_state.json").write_text(json.dumps({"a@x.com": {
        "node": None, "done": True, "stop_reason": "", "ended_at": at,
        "history": [{"node": "n1", "type": "linkedin_visit", "at": at, "result": "visited", "action": "visit"},
                    {"node": "n2", "type": "email", "at": at, "result": "email 1 queued", "action": "email"}]}}))
    r = results(client.dir, days=7, at=datetime(2026, 12, 17, tzinfo=UTC))
    assert r["sequence"]["visits"] == 1 and r["sequence"]["emails"] == 1 and r["sequence"]["finished"] == 1
    assert r["linkedin"] == {"invites": 0, "accepted": 0, "messages": 0, "replies": 0}
    w = build(client.dir, datetime(2026, 12, 17, tzinfo=UTC))
    assert w["sequence"]["visits"] == 1
    assert sq.node_progress(folder)["n1"]["passed"] == 1


def test_account_book_counts_light_touches_per_day(client):
    tree_campaign(client, sq.template("warm_up", 1), n=1, emails=False)
    acc = accounts(client.dir)[0]
    book = AccountBook(client.dir)
    assert book.left(acc, "visit", MON_10_NY) == 40
    book.record(acc, "visit", MON_10_NY)
    assert book.left(acc, "visit", MON_10_NY) == 39
    assert book.left(acc, "visit", MON_10_NY + timedelta(days=1)) == 40
    assert book.left(acc, "invite", MON_10_NY) == 10


@pytest.mark.parametrize("tid", list(sq.TEMPLATES))
def test_every_template_runs_without_errors(client, settings, tid):
    tree_campaign(client, sq.template(tid, 2), n=1)
    fake, clock = TreeUnipile(1), [MON_10_NY]
    fake.connected.add("P1")
    sender = DrivenSender()
    for _ in range(25):
        ap = run(client, settings, fake, clock, sender=sender)
        assert ap.report.errors == []
        clock[0] += timedelta(days=1)
    assert seqstate(client)["pat1@co1.com"]["done"]


def test_a_sender_counts_without_an_instantly_key(client, settings, monkeypatch):
    monkeypatch.delenv("INSTANTLY_API_KEY", raising=False)
    sender = DrivenSender()
    ap = Autopilot(make_pipe(client, settings, FakeLLM({}), sender=sender), cfg())
    assert ap._sender() is sender


def test_linkedin_only_lists_need_no_email_checker():
    from gtm.listbuilder import ListBuilder, ListReport
    lead = person(1, "co1.com")
    lead.email, lead.verification, lead.status = "p@co1.com", "", "enriched"
    kw = dict(client="c", campaign="x", leads=None, source=None, enrichers=[], verifier=None, events=None,
              suppression=None, known_keys=set(), known_emails=set(), max_per_company=3)
    ListBuilder(**kw).verify([lead], False, ListReport())
    assert lead.status == "enriched"                     # an email campaign waits for a checker
    ListBuilder(**kw, unverified_ok=True).verify([lead], False, ListReport())
    assert lead.status == "verified"                     # LinkedIn-only: no email goes out


def test_copy_edited_by_a_person_is_never_auto_approved():
    from gtm.linkedin import edited_by_person
    assert edited_by_person({"edited_by": "someone@example.com", "approved": False})
    assert not edited_by_person({"edited_by": "autopilot"})
    assert not edited_by_person({})


def test_a_linkedin_only_signal_lead_without_an_email_runs_its_steps(client, settings):
    folder = tree_campaign(client, sq.template("linkedin_only", 1), n=1, status="qualified", emails=False)
    store = LeadStore(folder)
    leads = store.load()
    leads[0].email, leads[0].verification = "", ""
    leads[0].signal = {"group": "keywords", "action": "commented", "topic": "month-end close"}
    store.save(leads)
    copy = json.loads((folder / "linkedin_copy.json").read_text())
    (folder / "linkedin_copy.json").write_text(json.dumps({**copy, "invite_note": "{{signal_line}} Hi {{first_name}}."}))
    fake, clock = TreeUnipile(1), [MON_10_NY]
    run(client, settings, fake, clock)
    assert "li:pat-1" in seqstate(client)
    assert fake.invites[0][2] == "Saw your comment on a post about month-end close. Hi Pat."
