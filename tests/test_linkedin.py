import json
from datetime import datetime, timedelta, timezone

import httpx2 as httpx
import pytest
import yaml
from conftest import FakeLLM, make_critique, make_sequence
from test_autopilot import ReplySender, cfg, make_pipe, planned
from test_phase2 import person

from gtm.approvals import SendLater
from gtm import linkedin as li
from gtm.autopilot import Autopilot
from gtm.checks import check_linkedin
from gtm.leads import LeadStore
from gtm.operator import LaunchRecord
from gtm.providers.unipile import (CannotInviteYet, Disconnected, InviteLimit, NotFound, PushBack, Throttled,
                                   Unipile, public_identifier, trim_note)
from gtm.report import results
from gtm.schemas import CampaignPlan, Claim, LinkedInCopy, ReplyDecision, ReplyDecisions
from gtm.store import ClientStore

SLUG = "cfos-hiring-controllers"
UTC = timezone.utc
MON_10_NY = datetime(2026, 12, 14, 15, 0, tzinfo=UTC)          # Monday 10:00 in New York
UPLOADED = "2026-12-11T15:00:00+00:00"                          # the Friday before


@pytest.fixture
def client(settings, brain, general_icp) -> ClientStore:
    s = ClientStore(settings.data_dir, "northwind")
    for doc, model in (("brain", brain), ("general_icp", general_icp)):
        s.save(doc, model)
        s.approve(doc, by="lead")
    return s


class FakeUnipile:
    """Unipile v2 as the runner sees it: profiles, relation requests, relations, chats."""

    def __init__(self):
        self.profiles: dict[str, dict] = {}
        self.invites, self.started, self.sent = [], [], []
        self.connected: set[str] = set()
        self.msgs: dict[str, list[dict]] = {}
        self.chat_people: dict[str, str] = {}
        self.account_state = "running"
        self.fail_invite: Exception | None = None
        self.clock = [MON_10_NY]
        self.n = 0

    def account(self, account_id):
        return {"object": "Account", "id": account_id, "provider": "linkedin", "status": self.account_state,
                "is_locked": False}

    def profile(self, account_id, user_id):
        if user_id not in self.profiles:
            raise NotFound("Unipile GET /acc-1/users/x -> 404 resource/not_found: no such user")
        return self.profiles[user_id]

    def invite(self, account_id, user_id, note=""):
        if self.fail_invite:
            raise self.fail_invite
        self.invites.append((account_id, user_id, note))
        return {"object": "RelationRequest", "type": "sent", "id": f"rr-{user_id}"}

    def relations(self, account_id, limit=100):
        return [{"object": "UserRelation", "id": f"rel-{p}", "user": {"id": p}} for p in self.connected]

    def _add(self, chat_id, text, mine):
        self.n += 1
        msg = {"object": "Message", "id": f"m{self.n}", "text": text, "is_sender": mine, "chat_id": chat_id,
               "timestamp": (self.clock[0] + timedelta(seconds=self.n)).isoformat()}
        self.msgs.setdefault(chat_id, []).insert(0, msg)                 # newest first, like the API
        return msg

    def chat_with(self, account_id, user_id):
        return [{"chat_id": cid, "has_history": True} for cid, pid in self.chat_people.items() if pid == user_id]

    def start_chat(self, account_id, user_id, text):
        chat_id = f"chat-{user_id}"
        self.chat_people[chat_id] = user_id
        self.started.append((account_id, user_id, text))
        return {"chat_id": chat_id, "message_id": self._add(chat_id, text, True)["id"]}

    def send_message(self, account_id, chat_id, text):
        self.sent.append((chat_id, text))
        return {"message_id": self._add(chat_id, text, True)["id"]}

    def chats(self, account_id, limit=50):
        return [{"object": "Chat", "id": cid, "type": "1to1", "user": {"id": pid},
                 "last_message_timestamp": self.msgs[cid][0]["timestamp"]}
                for cid, pid in self.chat_people.items() if self.msgs.get(cid)]

    def messages(self, account_id, chat_id, limit=50):
        return list(self.msgs.get(chat_id, []))

    # what the lead or the account owner does on LinkedIn
    def lead_writes(self, user_id, text):
        chat_id = f"chat-{user_id}"
        self.chat_people.setdefault(chat_id, user_id)
        self._add(chat_id, text, False)

    def owner_writes(self, user_id, text):
        chat_id = f"chat-{user_id}"
        self.chat_people.setdefault(chat_id, user_id)
        self._add(chat_id, text, True)


def copy_doc(**kw) -> dict:
    return {"invite_note": "Hi {{first_name}}, I work with finance leaders on month-end close. Glad to connect.",
            "message_1": "Thanks for connecting, {{first_name}}. Acme Analytics cut close from 12 to 4 days. "
                         "Worth a look for {{company_name}}?",
            "message_2": "{{first_name}}, is close speed a priority this quarter?", "approved": True, **kw}


def setup_campaign(client, n=2, *, email=True, linkedin=True, accounts=None, copy=None, status="active"):
    folder = client.dir / "campaigns" / SLUG
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "brief.yaml").write_text(yaml.safe_dump({"name": "CFOs", "goal": "g", "offer_or_lead_magnet": "o",
                                                       "sender_emails": ["dana@getnorthwind.com"]}))
    seq = make_sequence()
    client.save("sequence", seq, campaign=SLUG)
    client.save("critique", make_critique(seq), campaign=SLUG)
    client.approve("sequence", by="lead", campaign=SLUG)
    leads = []
    for i in range(1, n + 1):
        lead = person(i, f"co{i}.com")
        lead.email, lead.verification = f"pat{i}@co{i}.com", "verified"
        lead.status = "uploaded" if email else "researched"
        lead.linkedin_url = f"https://www.linkedin.com/in/pat-{i}/"
        lead.updated_at = UPLOADED
        leads.append(lead)
    LeadStore(folder).save(leads)
    LaunchRecord(folder).save({"campaign_id": "cmp-1", "sequence_version": 1, "status": status})
    (folder / "channels.json").write_text(json.dumps({"email": {"enabled": email},
                                                      "linkedin": {"enabled": linkedin, "accounts": []}}))
    if copy is not False:
        (folder / "linkedin_copy.json").write_text(json.dumps(copy or copy_doc()))
    (client.dir / "linkedin").mkdir(exist_ok=True)
    (client.dir / "linkedin" / "accounts.json").write_text(json.dumps(accounts if accounts is not None else [
        {"account_id": "acc-1", "name": "Dana Reyes", "daily_invites": 10, "daily_messages": 20,
         "timezone": "America/New_York", "working_hours": "09:00-18:00", "enabled": True}]))
    return folder


def make_ap(client, settings, fake, clock, llm=None, sender=None, **kw):
    ap = Autopilot(make_pipe(client, settings, llm or FakeLLM({}), sender=sender or ReplySender()),
                   cfg(**kw), wallclock=lambda: clock[0])
    ap.linkedin_client, ap.linkedin_sleep = fake, lambda s: None
    if fake is not None:
        fake.clock = clock
    return ap


def fake_with_profiles(n=2) -> FakeUnipile:
    fake = FakeUnipile()
    for i in range(1, n + 1):
        fake.profiles[f"pat-{i}"] = {"object": "UserProfile", "id": f"P{i}", "public_identifier": f"pat-{i}",
                                     "provider": "linkedin", "specifics": {"member_id": f"P{i}",
                                                                           "network_distance": "SECOND_DEGREE"}}
    return fake


def state(client) -> dict:
    return json.loads((client.dir / "campaigns" / SLUG / "linkedin_state.json").read_text())


def book(client) -> dict:
    return json.loads((client.dir / "linkedin" / "state.json").read_text())


def decision(reply_id, category="question", answer="Happy to explain how it works.", needs_human=False):
    return ReplyDecision(reply_id=reply_id, category=category, summary="asked", answer=answer,
                         needs_human=needs_human, follow_up_days=0, referred_contact="", offered_slot_ids=[],
                         book_slot_id="", unanswered_question="")


# --------------------------------------------------------------------------- Unipile client
def test_public_identifier_and_note_trimming():
    assert public_identifier("https://www.linkedin.com/in/pat-lee-12ab/?utm=x") == "pat-lee-12ab"
    assert public_identifier("linkedin.com/in/j%C3%B6rg") == "jörg"
    assert public_identifier("https://www.linkedin.com/company/acme") == ""
    long = "Hi Pat. " + "word " * 80
    trimmed = trim_note(long)
    assert len(trimmed) <= 300 and not trimmed.endswith(" wor") and trimmed.startswith("Hi Pat.")
    assert trim_note("short") == "short"


def test_unipile_v2_paths_bodies_and_errors_never_show_the_key():
    seen = []

    def handler(request):
        assert request.headers["X-API-KEY"] == "sk-secret-123"
        path, body = request.url.path, request.content.decode()
        seen.append((request.method, path, body))
        if path == "/v2/acc-1/users/me/relation-requests":
            if "P2" in body:
                return httpx.Response(403, json={"type": "provider/usage_limit_reached", "status": 403,
                                                 "detail": "You have reached the limit for relation requests."})
            if "P3" in body:
                return httpx.Response(422, json={"type": "provider/unprocessable_entity", "status": 422,
                                                 "detail": "This user has already handled a request from you in "
                                                           "the past 3 weeks. Please wait until you can send a new one."})
            return httpx.Response(201, json={"object": "RelationRequest", "type": "sent", "id": "rr1"})
        if path == "/v2/acc-1/chats":
            return httpx.Response(429, headers={"retry-after": "34"}, json={"type": "api/too_many_requests"})
        if path == "/v2/acc-2/chats":
            return httpx.Response(401, json={"type": "account/disconnected", "detail": "disconnected"})
        if path == "/v2/acc-1/chats/send":
            return httpx.Response(200, json={"object": "ChatStarted", "chat_id": "c1", "message_id": "m1"})
        if path == "/v2/acc-1/users/nobody":
            return httpx.Response(404, json={"type": "resource/not_found"})
        return httpx.Response(200, json={"object": "UserProfile", "id": "ACoP1", "public_identifier": "pat-1",
                                         "specifics": {"member_id": "ACoP1", "network_distance": "SECOND_DEGREE",
                                                       "relation_request_status": "PENDING"}})
    u = Unipile("sk-secret-123", http=httpx.Client(transport=httpx.MockTransport(handler)))
    m = Unipile.member(u.profile("acc-1", "pat-1"))
    assert m == {"id": "ACoP1", "member_id": "ACoP1", "public_identifier": "pat-1",
                 "network_distance": "SECOND_DEGREE", "pending": True}
    assert seen[0][:2] == ("GET", "/v2/acc-1/users/pat-1")
    u.invite("acc-1", "P1", "x" * 400)
    assert json.loads(seen[-1][2]) == {"user_id": "P1", "message": "x" * 300}
    assert u.start_chat("acc-1", "P1", "hi") == {"chat_id": "c1", "message_id": "m1"}
    assert json.loads(seen[-1][2]) == {"text": "hi", "users_ids": ["P1"]}
    with pytest.raises(InviteLimit) as e1:
        u.invite("acc-1", "P2")
    with pytest.raises(CannotInviteYet):
        u.invite("acc-1", "P3")
    with pytest.raises(Throttled) as e2:
        u.chats("acc-1")
    with pytest.raises(Disconnected):
        u.chats("acc-2")
    with pytest.raises(NotFound):
        u.profile("acc-1", "nobody")
    assert e2.value.retry_after == 34 and isinstance(e1.value, PushBack)
    assert "sk-secret" not in str(e1.value) + str(e2.value) + repr(u)
    assert Unipile.account_status({"status": "disconnected", "is_locked": False}) == "disconnected"
    assert Unipile.account_status({"status": "running", "is_locked": True}) == "disconnected"
    assert Unipile.account_status({"status": "running", "is_locked": False}) == "ok"
    assert Unipile.chat_user({"participants": [{"is_self": True, "user": {"id": "me"}},
                                               {"is_self": False, "user": {"id": "P9"}}]}) == "P9"


# --------------------------------------------------------------------------- limits and hours
def test_hard_caps_and_defaults(tmp_path):
    (tmp_path / "linkedin").mkdir()
    (tmp_path / "linkedin" / "accounts.json").write_text(json.dumps([
        {"account_id": "a", "name": "A", "daily_invites": 80, "daily_messages": 500},
        {"account_id": "b", "name": "B", "timezone": "Not/AZone"}, {"name": "no id"}]))
    a, b = li.accounts(tmp_path)
    assert (a["daily_invites"], a["daily_messages"]) == (25, 50)
    assert (b["daily_invites"], b["daily_messages"], b["timezone"], b["working_hours"]) == \
        (10, 20, "America/New_York", "09:00-18:00")


def test_working_hours_follow_the_account_time_zone():
    ny = {"timezone": "America/New_York", "working_hours": "09:00-18:00"}
    tokyo = {"timezone": "Asia/Tokyo", "working_hours": "09:00-18:00"}
    assert li.in_hours(ny, MON_10_NY)
    assert not li.in_hours(ny, MON_10_NY - timedelta(hours=2))            # 08:00
    assert not li.in_hours(ny, MON_10_NY + timedelta(days=5))             # Saturday
    assert not li.in_hours(tokyo, MON_10_NY)                               # 00:00 Tuesday in Tokyo
    assert li.in_hours(tokyo, MON_10_NY + timedelta(hours=10))             # 10:00 in Tokyo
    night = {"timezone": "America/New_York", "working_hours": "22:00-02:00"}
    assert li.in_hours(night, datetime(2026, 12, 15, 5, 0, tzinfo=UTC))   # Tuesday 00:00: Monday's window
    assert not li.in_hours(night, datetime(2026, 12, 14, 5, 0, tzinfo=UTC))   # Sunday night's window


def test_daily_invite_cap_is_spread_over_runs_and_never_exceeded(client, settings):
    setup_campaign(client, n=12, accounts=[{"account_id": "acc-1", "name": "Dana Reyes", "daily_invites": 4,
                                            "timezone": "America/New_York", "enabled": True}])
    fake, clock = fake_with_profiles(12), [MON_10_NY]
    ap = make_ap(client, settings, fake, clock)
    ap.linkedin()
    first = len(fake.invites)
    assert 1 <= first < 4                                  # a share of the day, not all of it at 10:00
    for h in range(1, 9):                                  # the rest of the working day, hourly
        clock[0] = MON_10_NY + timedelta(hours=h)
        make_ap(client, settings, fake, clock).linkedin()
    assert len(fake.invites) == 4
    assert book(client)["acc-1"]["invites_today"] == 4
    clock[0] = MON_10_NY + timedelta(hours=12)             # 22:00: outside working hours
    make_ap(client, settings, fake, clock).linkedin()
    assert len(fake.invites) == 4
    clock[0] = MON_10_NY + timedelta(days=1, hours=7)      # Tuesday 17:00: a new day
    make_ap(client, settings, fake, clock).linkedin()
    assert len(fake.invites) > 4 and book(client)["acc-1"]["day"] == "2026-12-15"


# --------------------------------------------------------------------------- the sequence
def test_invite_accept_message_and_follow_up_timing(client, settings):
    setup_campaign(client, n=1)
    fake, clock = fake_with_profiles(1), [MON_10_NY]
    make_ap(client, settings, fake, clock).linkedin()
    assert fake.invites == [("acc-1", "P1", "Hi Pat, I work with finance leaders on month-end close. Glad to connect.")]
    assert state(client)["pat1@co1.com"]["stage"] == "invited"

    clock[0] += timedelta(hours=1)
    make_ap(client, settings, fake, clock).linkedin()
    assert fake.started == [] and state(client)["pat1@co1.com"]["stage"] == "invited"

    fake.connected.add("P1")
    clock[0] += timedelta(hours=1)
    make_ap(client, settings, fake, clock).linkedin()
    assert state(client)["pat1@co1.com"]["stage"] == "accepted" and fake.started == []   # message a day later

    clock[0] += timedelta(days=1)
    r = make_ap(client, settings, fake, clock)
    r.linkedin()
    assert fake.started[0][2].startswith("Thanks for connecting, Pat. Acme Analytics") and "Co1?" in fake.started[0][2]
    assert state(client)["pat1@co1.com"]["stage"] == "messaged"
    assert any("LinkedIn: sent" in a for a in r.report.actions)

    clock[0] += timedelta(days=2)
    make_ap(client, settings, fake, clock).linkedin()
    assert fake.sent == []                                  # follow-up after 4 days, not 2
    clock[0] += timedelta(days=2)                           # due on Saturday: LinkedIn waits for Monday
    make_ap(client, settings, fake, clock).linkedin()
    assert fake.sent == []
    clock[0] += timedelta(days=2)
    make_ap(client, settings, fake, clock).linkedin()
    assert fake.sent == [("chat-P1", "Pat, is close speed a priority this quarter?")]
    assert state(client)["pat1@co1.com"]["stage"] == "followed_up"
    clock[0] += timedelta(days=7)
    make_ap(client, settings, fake, clock).linkedin()
    assert len(fake.sent) == 1                              # one follow-up only

    r = results(client.dir, days=30, at=clock[0])
    assert r["linkedin"] == {"invites": 1, "accepted": 1, "messages": 2, "replies": 0}


def test_first_degree_gets_the_message_at_once_and_leads_without_profile_are_skipped(client, settings):
    folder = setup_campaign(client, n=2)
    leads = LeadStore(folder).load()
    leads[1].linkedin_url = ""
    LeadStore(folder).save(leads)
    fake, clock = fake_with_profiles(1), [MON_10_NY]
    fake.profiles["pat-1"]["specifics"]["network_distance"] = "FIRST_DEGREE"
    make_ap(client, settings, fake, clock).linkedin()
    assert fake.invites == [] and len(fake.started) == 1
    assert state(client)["pat2@co2.com"] == {**state(client)["pat2@co2.com"], "stage": "skipped"}


def test_waits_until_the_email_went_out_and_the_copy_is_approved(client, settings):
    setup_campaign(client, n=1, status="paused")
    fake, clock = fake_with_profiles(1), [MON_10_NY]
    make_ap(client, settings, fake, clock).linkedin()
    assert fake.invites == []                                # email sending has not started
    folder = setup_campaign(client, n=1, copy=copy_doc(approved=False))
    ap = make_ap(client, settings, fake, clock, auto_approve=False)
    ap.linkedin()
    assert fake.invites == [] and "approve the LinkedIn messages" in ap.report.note()
    ap = make_ap(client, settings, fake, clock)              # the Reviewer on auto approves copy that passes
    ap.linkedin()
    assert json.loads((folder / "linkedin_copy.json").read_text())["approved_by"] == "autopilot"
    assert len(fake.invites) == 1


def test_spreads_leads_over_accounts_and_keeps_them_there(client, settings):
    setup_campaign(client, n=4, accounts=[
        {"account_id": "acc-1", "name": "Dana Reyes", "enabled": True},
        {"account_id": "acc-2", "name": "Sam Ortiz", "enabled": True},
        {"account_id": "acc-3", "name": "Off Account", "enabled": False}])
    fake, clock = fake_with_profiles(4), [MON_10_NY]
    make_ap(client, settings, fake, clock).linkedin()
    by_account = {e: r["account_id"] for e, r in state(client).items()}
    assert sorted(by_account.values()) == ["acc-1", "acc-1", "acc-2", "acc-2"]
    assert {a for a, _, _ in fake.invites} <= {"acc-1", "acc-2"}
    clock[0] += timedelta(hours=1)
    make_ap(client, settings, fake, clock).linkedin()
    assert {e: r["account_id"] for e, r in state(client).items()} == by_account


# --------------------------------------------------------------------------- push-back
def test_push_back_pauses_the_account_for_48_hours(client, settings):
    setup_campaign(client, n=3)
    fake, clock = fake_with_profiles(3), [MON_10_NY]
    fake.fail_invite = PushBack("Unipile POST /acc-1/users/me/relation-requests -> 403 provider/restricted")
    ap = make_ap(client, settings, fake, clock)
    ap.linkedin()
    e = book(client)["acc-1"]
    assert e["status"] == "paused" and e["paused_until"].startswith("2026-12-16T15:00")
    assert "rest until" in ap.report.note()
    fake.fail_invite = None
    clock[0] += timedelta(hours=24)
    make_ap(client, settings, fake, clock).linkedin()
    assert fake.invites == []                                # still resting
    clock[0] += timedelta(hours=25)
    make_ap(client, settings, fake, clock).linkedin()
    assert book(client)["acc-1"]["status"] == "ok" and fake.invites


def test_disconnected_account_waits_for_a_person(client, settings):
    setup_campaign(client, n=1)
    fake, clock = fake_with_profiles(1), [MON_10_NY]
    fake.account_state = "disconnected"
    ap = make_ap(client, settings, fake, clock)
    ap.linkedin()
    assert book(client)["acc-1"]["status"] == "disconnected" and fake.invites == []
    assert "reconnect LinkedIn account Dana Reyes" in ap.report.note()


# --------------------------------------------------------------------------- replies and stops
def _messaged(client, settings, fake, clock):
    fake.profiles["pat-1"]["specifics"]["network_distance"] = "FIRST_DEGREE"
    make_ap(client, settings, fake, clock).linkedin()
    assert state(client)["pat1@co1.com"]["stage"] == "messaged"


def test_linkedin_reply_goes_through_the_reply_handler_and_is_answered_in_the_chat(client, settings):
    setup_campaign(client, n=1)
    fake, clock = fake_with_profiles(1), [MON_10_NY]
    _messaged(client, settings, fake, clock)
    fake.lead_writes("P1", "Interesting. How does it work with NetSuite?")
    clock[0] += timedelta(hours=1)
    msg_id = fake.msgs["chat-P1"][0]["id"]
    llm = FakeLLM({"ReplyDecisions": [ReplyDecisions(decisions=[decision(f"li:{msg_id}")])]})
    sender = ReplySender()
    ap = make_ap(client, settings, fake, clock, llm=llm, sender=sender, reply_mode="send")
    ap.linkedin()

    prompt = [p for name, p in llm.calls if name == "ReplyDecisions"][0]
    assert "How does it work with NetSuite?" in prompt and "linkedin" in prompt
    rows = [json.loads(x) for x in (client.dir / "campaigns" / SLUG / "replies.jsonl").read_text().splitlines()]
    assert rows[0]["channel"] == "linkedin" and rows[0]["status"] == "answered" and rows[0]["from"] == "pat1@co1.com"
    assert fake.sent == [("chat-P1", "Happy to explain how it works.")]
    assert state(client)["pat1@co1.com"]["stage"] == "replied"
    assert sender.blocked == ["pat1@co1.com"] and sender.interest == [("pat1@co1.com", "question")]  # emails stop
    deals = json.loads((client.dir / "crm" / "deals.json").read_text())
    assert "pat1@co1.com" in deals

    clock[0] += timedelta(hours=1)                           # read once: no second answer, no owner stop
    make_ap(client, settings, fake, clock, llm=FakeLLM({}), sender=sender, reply_mode="send").linkedin()
    assert len(fake.sent) == 1 and state(client)["pat1@co1.com"]["stage"] == "replied"


def test_draft_mode_keeps_linkedin_answers_as_drafts_and_sends_them_once_approved(client, settings, monkeypatch):
    monkeypatch.setattr(li, "SENT_HERE", ("queued", "approved"))   # as on a branch without gtm/approvals.py
    setup_campaign(client, n=1)
    fake, clock = fake_with_profiles(1), [MON_10_NY]
    _messaged(client, settings, fake, clock)
    fake.lead_writes("P1", "What does it cost?")
    msg_id = fake.msgs["chat-P1"][0]["id"]
    llm = FakeLLM({"ReplyDecisions": [ReplyDecisions(decisions=[decision(f"li:{msg_id}")])]})
    clock[0] += timedelta(hours=1)
    ap = make_ap(client, settings, fake, clock, llm=llm, reply_mode="draft")
    ap.linkedin()
    path = client.dir / "campaigns" / SLUG / "replies.jsonl"
    row = json.loads(path.read_text().splitlines()[0])
    assert row["status"] == "draft" and fake.sent == [] and "LinkedIn reply drafts" in ap.report.note()
    row.update(status="approved", approved_text="It depends on entities; can I send a range?", approved_by="kim")
    path.write_text(json.dumps(row) + "\n")
    clock[0] += timedelta(hours=1)
    make_ap(client, settings, fake, clock, reply_mode="draft").linkedin()
    assert fake.sent == [("chat-P1", "It depends on entities; can I send a range?")]
    assert json.loads(path.read_text())["status"] == "answered"


def test_owner_writing_by_hand_stops_the_lead(client, settings):
    setup_campaign(client, n=1)
    fake, clock = fake_with_profiles(1), [MON_10_NY]
    _messaged(client, settings, fake, clock)
    fake.owner_writes("P1", "Hey Pat, saw you at the conference!")
    clock[0] += timedelta(days=5)
    ap = make_ap(client, settings, fake, clock)
    ap.linkedin()
    assert state(client)["pat1@co1.com"]["stop_reason"] == "owner_wrote" and fake.sent == []


def test_owner_already_talking_to_a_connection_is_never_messaged(client, settings):
    setup_campaign(client, n=1)
    fake, clock = fake_with_profiles(1), [MON_10_NY]
    fake.profiles["pat-1"]["specifics"]["network_distance"] = "FIRST_DEGREE"
    fake.owner_writes("P1", "Good to see you last week")
    make_ap(client, settings, fake, clock).linkedin()
    assert fake.started == [] and fake.sent == []
    assert state(client)["pat1@co1.com"]["stop_reason"] == "owner_wrote"


def test_email_reply_and_unsubscribe_stop_linkedin(client, settings):
    folder = setup_campaign(client, n=3)
    fake, clock = fake_with_profiles(3), [MON_10_NY]
    (folder / "replies.jsonl").write_text(json.dumps({"reply_id": "r1", "from": "pat1@co1.com",
                                                      "category": "question", "status": "draft"}) + "\n"
                                          + json.dumps({"reply_id": "r2", "from": "pat3@co3.com",
                                                        "category": "out_of_office", "status": "logged"}) + "\n")
    (client.dir / "suppression.txt").write_text("co2.com\n")
    make_ap(client, settings, fake, clock).linkedin()
    s = state(client)
    assert s["pat1@co1.com"]["stop_reason"] == "replied"
    assert s["pat2@co2.com"]["stop_reason"] == "unsubscribed or not interested"
    assert s["pat3@co3.com"]["stage"] == "invited"            # an out-of-office is not a reply
    assert [p for _, p, _ in fake.invites] == ["P3"]


def test_linkedin_unsubscribe_suppresses_every_channel(client, settings):
    setup_campaign(client, n=1)
    fake, clock = fake_with_profiles(1), [MON_10_NY]
    _messaged(client, settings, fake, clock)
    fake.lead_writes("P1", "Please stop messaging me.")
    msg_id = fake.msgs["chat-P1"][0]["id"]
    llm = FakeLLM({"ReplyDecisions": [ReplyDecisions(decisions=[decision(f"li:{msg_id}", "unsubscribe", "")])]})
    clock[0] += timedelta(hours=1)
    sender = ReplySender()
    make_ap(client, settings, fake, clock, llm=llm, sender=sender, reply_mode="send").linkedin()
    assert "pat1@co1.com" in (client.dir / "suppression.txt").read_text()
    assert "pat1@co1.com" in sender.blocked and fake.sent == []


# --------------------------------------------------------------------------- waiting and modes
def test_missing_keys_and_accounts_are_reported_as_waiting(client, settings, monkeypatch):
    monkeypatch.delenv("UNIPILE_API_KEY", raising=False)
    setup_campaign(client, n=1, accounts=[])
    ap = make_ap(client, settings, None, [MON_10_NY])
    ap.linkedin()
    assert "connect one in Settings → Integrations" in ap.report.note()
    setup_campaign(client, n=1)
    ap = make_ap(client, settings, None, [MON_10_NY])
    ap.linkedin()
    assert "finish the LinkedIn set-up" in ap.report.note() and "UNIPILE_API_KEY" not in ap.report.note()


def test_nothing_happens_without_linkedin_or_with_the_autopilot_off(client, settings):
    setup_campaign(client, n=1, linkedin=False)
    fake, clock = fake_with_profiles(1), [MON_10_NY]
    make_ap(client, settings, fake, clock).linkedin()
    assert not (client.dir / "campaigns" / SLUG / "linkedin_state.json").exists()
    setup_campaign(client, n=1)
    make_ap(client, settings, fake, clock, enabled=False).linkedin()
    assert fake.invites == []


def test_linkedin_only_campaign_invites_ready_leads_and_never_uploads_emails(client, settings):
    setup_campaign(client, n=1, email=False, status="")
    fake, clock = fake_with_profiles(1), [MON_10_NY]
    make_ap(client, settings, fake, clock).linkedin()
    assert len(fake.invites) == 1
    ap = make_ap(client, settings, fake, clock)
    from gtm.autopilot import CampaignState
    assert ap._launch(SLUG, CampaignState()) is None
    assert ap.pipe.providers.sender.uploads == []


# --------------------------------------------------------------------------- copy, plan, results
def test_linkedin_copy_checks(brain):
    seq = make_sequence()
    ok = LinkedInCopy(invite_note="Hi {{first_name}}, glad to connect.", message_1="Thanks {{first_name}}.",
                      message_2="", claims=[], notes_for_reviewer="")
    assert [i for i in check_linkedin(ok, brain=brain, seq=seq) if i.severity == "block"] == []
    bad = LinkedInCopy(invite_note="See https://northwind.example " + "x" * 300, message_1="Hi {{nickname}}",
                       message_2="Globex saved 60 hours " + "y" * 500, claims=[Claim(text="x", proof_id="P9")],
                       notes_for_reviewer="")
    rules = {i.rule for i in check_linkedin(bad, brain=brain, seq=seq) if i.severity == "block"}
    assert rules == {"linkedin-length", "links", "unknown-variable", "unsupported-claim", "unnamed-customer"}


def test_copywriter_writes_linkedin_copy_only_when_linkedin_is_on(client, settings, campaign_icp):
    folder = setup_campaign(client, n=1, copy=False)
    client.save("campaign_icp", campaign_icp, campaign=SLUG)
    client.approve("campaign_icp", by="lead", campaign=SLUG)
    seq = make_sequence()
    long_note = LinkedInCopy(invite_note="Hi {{first_name}} " + "z" * 320, message_1="Thanks {{first_name}}.",
                             message_2="", claims=[], notes_for_reviewer="")
    fixed = long_note.model_copy(update={"invite_note": "Hi {{first_name}}, glad to connect."})
    llm = FakeLLM({"Sequence": [seq], "Critique": [make_critique(seq)], "LinkedInCopy": [long_note, fixed]})
    make_pipe(client, settings, llm).write_copy(SLUG)
    doc = json.loads((folder / "linkedin_copy.json").read_text())
    assert doc["invite_note"] == "Hi {{first_name}}, glad to connect." and doc["approved"] is False
    assert [n for n, _ in llm.calls].count("LinkedInCopy") == 2   # revised once for the length

    (folder / "channels.json").unlink()
    (folder / "linkedin_copy.json").unlink()
    llm = FakeLLM({"Sequence": [seq], "Critique": [make_critique(seq)]})
    make_pipe(client, settings, llm).write_copy(SLUG)
    assert not (folder / "linkedin_copy.json").exists()


def test_strategist_may_add_linkedin_to_new_campaigns_only_with_an_account(client, settings):
    (client.dir / "linkedin").mkdir()
    (client.dir / "linkedin" / "accounts.json").write_text(json.dumps([{"account_id": "acc-1", "name": "Dana",
                                                                        "enabled": True}]))
    pc = planned()
    pc.channels = "email+linkedin"
    llm = FakeLLM({"CampaignPlan": [CampaignPlan(campaigns=[pc], skipped_ideas=[])]})
    ap = Autopilot(make_pipe(client, settings, llm), cfg())
    ap.plan()
    assert "linkedin_accounts" in llm.calls[0][1]
    ch = json.loads((client.dir / "campaigns" / SLUG / "channels.json").read_text())
    assert ch["linkedin"]["enabled"] is True
    (client.dir / "campaigns" / SLUG / "channels.json").write_text(json.dumps({"linkedin": {"enabled": False}}))
    assert li.plan_channels(client.dir, SLUG, "email+linkedin") is False   # the app owns it now
    assert li.plan_channels(client.dir, "other", "email") is False


def test_results_keep_old_keys_and_add_linkedin(client):
    r = results(client.dir, days=7)
    assert r["linkedin"] == {"invites": 0, "accepted": 0, "messages": 0, "replies": 0}
    assert {"meetings_booked", "replies", "campaigns", "pipeline"} <= set(r)


def test_channel_sender_for_approved_drafts_sends_in_the_chat_and_respects_hours(client, settings):
    setup_campaign(client, n=1)
    fake, clock = fake_with_profiles(1), [MON_10_NY]
    _messaged(client, settings, fake, clock)
    ap = make_ap(client, settings, fake, clock)
    row = {"channel": "linkedin", "chat_id": "chat-P1", "account_id": "acc-1", "lead_email": "pat1@co1.com"}
    li.send_in_chat(ap, SLUG, row, "Sure, Tuesday works.")
    assert fake.sent == [("chat-P1", "Sure, Tuesday works.")]
    assert "Sure, Tuesday works." in state(client)["pat1@co1.com"]["sent_texts"]   # not taken for the owner's
    clock[0] = MON_10_NY + timedelta(hours=12)
    with pytest.raises(SendLater, match="working hours"):
        li.send_in_chat(make_ap(client, settings, fake, clock), SLUG, row, "late")
