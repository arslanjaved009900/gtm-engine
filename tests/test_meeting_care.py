import json
from datetime import date, datetime, timedelta, timezone

import httpx2 as httpx
from conftest import FakeLLM
from test_autopilot import SLUG, ReplySender, _live, cfg, client, make_pipe, reply  # noqa: F401 (fixture)
from test_booking import FakeCalendar, decision, rules

from gtm import approvals, weekly
from gtm.autopilot import Autopilot
from gtm.booking import GoogleCalendar, MeetingBook, MicrosoftCalendar, Slot, find_slots
from gtm.crm import Pipeline as Deals
from gtm.followups import FollowUps
from gtm.meetings import reminder_text, send_reminders, sync_calendar
from gtm.schemas import ReplyDecisions

UTC = timezone.utc
MON_NOON = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)


class CareCalendar(FakeCalendar):
    """A calendar that also reads, moves and cancels events."""

    def __init__(self, busy=(), events=None, fail_read=False):
        super().__init__(busy)
        self.events = events or {}
        self.moved, self.cancelled, self.fail_read = [], [], fail_read

    def book(self, slot, *, title, description, attendee):
        info = super().book(slot, title=title, description=description, attendee=attendee)
        self.events["ev"] = {"status": "confirmed", "start": slot.start, "end": slot.end,
                             "attendees": {attendee: "needsAction"}}
        return info

    def event(self, event_id):
        if self.fail_read:
            raise RuntimeError("calendar down")
        return self.events.get(event_id)

    def move(self, event_id, slot):
        self.moved.append((event_id, slot))
        return {"event_id": event_id, "link": "https://meet/new"}

    def cancel(self, event_id):
        self.cancelled.append(event_id)


def _ap(client, settings, llm, sender, calendar, at=MON_NOON, **kw):
    return Autopilot(make_pipe(client, settings, llm, sender=sender),
                     cfg(**{"reply_mode": "send", "booking": rules(), **kw}), calendar=calendar, wallclock=lambda: at)


def _book(client, start, *, email="pat@acme.com", status="booked", thread=True, booked_at=None):
    book = MeetingBook(client.dir)
    slot = Slot(start, start + timedelta(minutes=20))
    m = book.add(email, slot, {"event_id": "ev", "link": "https://meet/x"}, campaign=SLUG, title="Intro",
                 thread={"reply_to_id": "r0", "eaccount": "dana@getnorthwind.com", "subject": "month-end close",
                         "channel": "email"} if thread else None)
    m["status"] = status
    m["booked_at"] = (booked_at or MON_NOON - timedelta(days=3)).isoformat()
    book.save()
    return m


def _rows(client):
    path = client.dir / "campaigns" / SLUG / "replies.jsonl"
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


# --------------------------------------------------------------------------- booking keeps the thread
def test_a_booked_meeting_keeps_the_thread_it_was_agreed_in(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    slot = find_slots([], rules(), now_at=MON_NOON, minutes=20)[0]
    MeetingBook(client.dir).offer("pat@acme.com", [slot])
    sender = ReplySender(replies=[reply(1, "First one please")])
    llm = FakeLLM({"ReplyDecisions": [ReplyDecisions(decisions=[decision(book_slot_id=slot.id)])]})
    _ap(client, settings, llm, sender, CareCalendar()).replies()
    m = MeetingBook(client.dir).booked("pat@acme.com")
    assert m["thread"] == {"reply_to_id": "r1", "eaccount": "dana@getnorthwind.com", "subject": "month-end close",
                           "channel": "email"}
    assert m["reminders_sent"] == []
    row = _rows(client)[0]
    assert row["eaccount"] == "dana@getnorthwind.com" and row["channel"] == "email"


# --------------------------------------------------------------------------- reminders
def test_day_before_and_soon_reminders_go_once_in_the_thread(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    start = MON_NOON + timedelta(hours=24)
    _book(client, start)
    sender = ReplySender()
    ap = _ap(client, settings, FakeLLM({}), sender, None)
    assert send_reminders(ap) == 1
    [sent] = sender.sent
    assert sent["reply_to_id"] == "r0" and sent["eaccount"] == "dana@getnorthwind.com"
    assert "tomorrow" in sent["text"] and "https://meet/x" in sent["text"]
    assert "EST" in sent["text"]                         # host zone (the lead's location gives no zone here)
    assert MeetingBook(client.dir).meetings[0]["reminders_sent"] == ["24h"]
    assert send_reminders(ap) == 0                       # once
    soon = _ap(client, settings, FakeLLM({}), sender, None, at=start - timedelta(hours=2))
    assert send_reminders(soon) == 1 and "See you soon" in sender.sent[-1]["text"]
    assert MeetingBook(client.dir).meetings[0]["reminders_sent"] == ["24h", "soon"]
    assert [r["status"] for r in _rows(client)] == ["sent", "sent"]


def test_reminders_are_drafts_in_draft_mode_and_never_for_cancelled_meetings(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    _book(client, MON_NOON + timedelta(hours=22))
    _book(client, MON_NOON + timedelta(hours=23), email="kim@initech.com", status="cancelled")
    sender = ReplySender()
    ap = _ap(client, settings, FakeLLM({}), sender, None, reply_mode="draft")
    assert send_reminders(ap) == 1
    assert sender.sent == []
    [row] = _rows(client)
    assert row["status"] == "draft" and row["kind"] == "reminder" and row["reply_to_id"] == "r0"
    assert row["from"] == "pat@acme.com"


def test_no_day_before_reminder_for_a_meeting_booked_this_morning(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    _book(client, MON_NOON + timedelta(hours=24), booked_at=MON_NOON - timedelta(hours=2))
    sender = ReplySender()
    assert send_reminders(_ap(client, settings, FakeLLM({}), sender, None)) == 0
    assert sender.sent == []


def test_reminder_wording():
    text = reminder_text("24h", lead_first="Pat", sender_first="Dana", when="Tue 15 Dec, 10:00 AM EST",
                         link="https://meet/x")
    assert text.startswith("Hi Pat,") and text.endswith("Dana") and "Tue 15 Dec, 10:00 AM EST" in text
    assert "calendar invite" in reminder_text("soon", lead_first="", sender_first="", when="x", link="")


# --------------------------------------------------------------------------- reschedule and cancel by reply
def test_a_lead_moves_the_meeting_by_reply(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    old = _book(client, MON_NOON + timedelta(days=2))
    cal = CareCalendar(busy=[(datetime.fromisoformat(old["start"]), datetime.fromisoformat(old["end"]))])
    new = find_slots(cal.busy(MON_NOON, MON_NOON + timedelta(days=9)), rules(), now_at=MON_NOON, minutes=20)[1]
    MeetingBook(client.dir).offer("pat@acme.com", [new])
    sender = ReplySender(replies=[reply(2, "Can we do the second time instead?")])
    llm = FakeLLM({"ReplyDecisions": [ReplyDecisions(decisions=[decision(
        reply_id="r2", answer="Moved, the invite is updated.", book_slot_id=new.id, meeting_action="reschedule")])]})
    _ap(client, settings, llm, sender, cal).replies()
    assert cal.moved == [("ev", new)] and cal.booked == []           # moved, never booked twice
    m = MeetingBook(client.dir).meetings[0]
    assert m["status"] == "rescheduled" and m["rescheduled_from"] == old["start"]
    assert m["start"] == new.start.isoformat() and m["thread"]["reply_to_id"] == "r2" and m["reminders_sent"] == []
    assert [s["reply_to_id"] for s in sender.sent] == ["r2"]


def test_picking_a_slot_while_booked_moves_rather_than_double_books(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    _book(client, MON_NOON + timedelta(days=2))
    cal = CareCalendar()
    new = find_slots([], rules(), now_at=MON_NOON, minutes=20)[2]
    MeetingBook(client.dir).offer("pat@acme.com", [new])
    sender = ReplySender(replies=[reply(2, "That one")])
    llm = FakeLLM({"ReplyDecisions": [ReplyDecisions(decisions=[decision(reply_id="r2", book_slot_id=new.id)])]})
    _ap(client, settings, llm, sender, cal).replies()
    assert cal.booked == [] and len(cal.moved) == 1
    assert len(MeetingBook(client.dir).meetings) == 1


def test_a_lead_cancels_by_reply(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    _book(client, MON_NOON + timedelta(days=2))
    Deals(client.dir).move("pat@acme.com", "meeting_booked", "booked")
    cal = CareCalendar()
    sender = ReplySender(replies=[reply(2, "Something came up, please cancel.")])
    llm = FakeLLM({"ReplyDecisions": [ReplyDecisions(decisions=[decision(
        reply_id="r2", category="question", answer="No problem at all.", meeting_action="cancel")])]})
    _ap(client, settings, llm, sender, cal).replies()
    assert cal.cancelled == ["ev"]
    m = MeetingBook(client.dir).meetings[0]
    assert m["status"] == "cancelled" and m["cancelled_by"] == "lead"
    assert Deals(client.dir).deals["pat@acme.com"]["stage"] == "interested"
    assert [s["text"] for s in sender.sent] == ["No problem at all."]


def test_a_sensitive_cancel_waits_for_a_person(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    _book(client, MON_NOON + timedelta(days=2))
    cal = CareCalendar()
    sender = ReplySender(replies=[reply(2, "Cancel. Our lawyer will be in touch.")])
    llm = FakeLLM({"ReplyDecisions": [ReplyDecisions(decisions=[decision(
        reply_id="r2", answer="Understood.", meeting_action="cancel", sensitive="legal")])]})
    _ap(client, settings, llm, sender, cal).replies()
    assert cal.cancelled == [] and sender.sent == []
    assert MeetingBook(client.dir).meetings[0]["status"] == "booked"
    row = _rows(client)[0]
    assert row["status"] == "draft" and row["sensitive"] == "legal" and row["needs_human"] is True


# --------------------------------------------------------------------------- changes made in the calendar
def test_calendar_side_changes_are_followed(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    a = _book(client, MON_NOON + timedelta(days=1), email="a@acme.com")
    b = _book(client, MON_NOON + timedelta(days=2), email="b@acme.com")
    c = _book(client, MON_NOON + timedelta(days=3), email="c@acme.com")
    book = MeetingBook(client.dir)
    for m, ev in zip(book.meetings, ("ev-a", "ev-b", "ev-c")):
        m["event_id"] = ev
    book.save()
    moved_to = MON_NOON + timedelta(days=4)
    cal = CareCalendar(events={
        # ev-a deleted (missing)
        "ev-b": {"status": "confirmed", "start": moved_to, "end": moved_to + timedelta(minutes=20),
                 "attendees": {"b@acme.com": "accepted"}},
        "ev-c": {"status": "confirmed", "start": datetime.fromisoformat(c["start"]),
                 "end": datetime.fromisoformat(c["end"]), "attendees": {"c@acme.com": "declined"}}})
    ap = _ap(client, settings, FakeLLM({}), ReplySender(), cal)
    assert sync_calendar(ap, cal) == 3
    ms = {m["email"]: m for m in MeetingBook(client.dir).meetings}
    assert ms["a@acme.com"]["status"] == "cancelled" and ms["a@acme.com"]["cancelled_by"] == "calendar"
    assert ms["b@acme.com"]["start"] == moved_to.isoformat() and ms["b@acme.com"]["rescheduled_from"] == b["start"]
    assert ms["c@acme.com"]["status"] == "cancelled" and ms["c@acme.com"]["cancelled_by"] == "lead"
    [fu] = FollowUps(client.dir).items
    assert fu["kind"] == "meeting_declined" and fu["email"] == "c@acme.com" and fu["reply_id"] == "r0"
    assert a["email"] == "a@acme.com"


def test_a_calendar_error_never_stops_the_run(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    _book(client, MON_NOON + timedelta(hours=24))
    sender = ReplySender()
    ap = _ap(client, settings, FakeLLM({}), sender, CareCalendar(fail_read=True))
    ap.meeting_updates()
    assert any("calendar" in e for e in ap.report.errors)
    assert len(sender.sent) == 1                                 # the reminder still went out
    assert MeetingBook(client.dir).meetings[0]["status"] == "booked"


def _mock(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_google_event_move_and_cancel():
    seen = []

    def handler(request):
        if "oauth2" in str(request.url):
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        seen.append((request.method, request.url.path, request.url.params.get("sendUpdates")))
        if request.url.path.endswith("/gone"):
            return httpx.Response(410, json={})
        if request.method == "GET":
            return httpx.Response(200, json={"id": "ev1", "status": "confirmed",
                                             "start": {"dateTime": "2026-12-16T15:00:00Z"},
                                             "end": {"dateTime": "2026-12-16T15:20:00Z"},
                                             "attendees": [{"email": "Pat@acme.com", "responseStatus": "declined"}]})
        if request.method == "PATCH":
            assert json.loads(request.content)["start"]["dateTime"].startswith("2026-12-17T15:00")
            return httpx.Response(200, json={"id": "ev1", "hangoutLink": "https://meet/y"})
        return httpx.Response(204)

    cal = GoogleCalendar("id", "s", "r", http=_mock(handler))
    ev = cal.event("ev1")
    assert ev["attendees"] == {"pat@acme.com": "declined"} and ev["start"] == datetime(2026, 12, 16, 15, tzinfo=UTC)
    assert cal.event("gone") is None
    slot = Slot(datetime(2026, 12, 17, 15, tzinfo=UTC), datetime(2026, 12, 17, 15, 20, tzinfo=UTC))
    assert cal.move("ev1", slot)["link"] == "https://meet/y"
    cal.cancel("ev1")
    assert ("DELETE", "/calendar/v3/calendars/primary/events/ev1", "all") in seen
    assert ("PATCH", "/calendar/v3/calendars/primary/events/ev1", "all") in seen


def test_microsoft_event_move_and_cancel():
    def handler(request):
        if "login.microsoftonline.com" in str(request.url):
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        if request.method == "GET":
            assert request.headers["prefer"] == 'outlook.timezone="UTC"'
            return httpx.Response(200, json={"isCancelled": True, "start": {"dateTime": "2026-12-16T15:00:00.0000000"},
                                             "end": {"dateTime": "2026-12-16T15:20:00.0000000"}, "attendees": [
                                                 {"emailAddress": {"address": "pat@acme.com"},
                                                  "status": {"response": "accepted"}}]})
        if request.url.path.endswith("/cancel"):
            return httpx.Response(202)
        return httpx.Response(200, json={"id": "ev2", "onlineMeeting": {"joinUrl": "https://teams/y"}})

    cal = MicrosoftCalendar("id", "s", "r", mailbox="dana@northwind.example", http=_mock(handler))
    ev = cal.event("ev2")
    assert ev["status"] == "cancelled" and ev["attendees"] == {"pat@acme.com": "accepted"}
    slot = Slot(datetime(2026, 12, 17, 15, tzinfo=UTC), datetime(2026, 12, 17, 15, 20, tzinfo=UTC))
    assert cal.move("ev2", slot)["link"] == "https://teams/y"
    cal.cancel("ev2")


# --------------------------------------------------------------------------- out of office
class PausingSender(ReplySender):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.held = []

    def pause_lead(self, campaign_id, lead_email, until):
        self.held.append((campaign_id, lead_email, until))


def test_out_of_office_queues_a_check_in_after_the_return_date(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    sender = PausingSender(replies=[reply(1, "I am out of the office until 5 January.")])
    llm = FakeLLM({"ReplyDecisions": [ReplyDecisions(decisions=[decision(
        category="out_of_office", answer="", return_date="2027-01-05")])]})
    _ap(client, settings, llm, sender, None).replies()
    [item] = FollowUps(client.dir).items
    assert item["kind"] == "out_of_office" and item["due"].startswith("2027-01-06")
    assert item["reply_id"] == "r1" and item["eaccount"] == "dana@getnorthwind.com"
    [(cid, email, until)] = sender.held
    assert cid == "cmp-1" and email == "pat@acme.com" and until.date() == date(2027, 1, 8)
    assert sender.sent == []


def test_out_of_office_uses_the_date_our_sender_read(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    r = {**reply(1, "Away"), "auto_reply": True, "return_date": "2026-12-22"}
    sender = ReplySender(replies=[r])
    llm = FakeLLM({"ReplyDecisions": [ReplyDecisions(decisions=[decision(category="out_of_office", answer="")])]})
    _ap(client, settings, llm, sender, None).replies()
    assert FollowUps(client.dir).items[0]["due"].startswith("2026-12-23")


# --------------------------------------------------------------------------- approved drafts and the ladder
def _draft(i, *, status="approved", unchanged=True, channel="email", needs_human=False):
    return {"reply_id": f"r{i}", "at": "2026-12-14T10:00:00Z", "from": f"p{i}@acme.com", "category": "question",
            "answer": "Draft answer.", "needs_human": needs_human, "status": status, "subject": "month-end close",
            "eaccount": "dana@getnorthwind.com", "channel": channel,
            **({"approved_text": "Draft answer." if unchanged else "Edited answer.", "approved_unchanged": unchanged,
                "approved_by": "kim@client.com", "approved_at": "2026-12-14T11:00:00Z"} if status == "approved" else {})}


def _write_rows(client, rows, junk=False):
    path = client.dir / "campaigns" / SLUG / "replies.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows) + ("not json\n" if junk else ""))


def test_approved_drafts_are_sent_and_counted(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    _write_rows(client, [_draft(1), _draft(2, unchanged=False), _draft(3, status="draft"),
                         _draft(4, channel="linkedin")], junk=True)
    sender = ReplySender()
    ap = _ap(client, settings, FakeLLM({}), sender, None, reply_mode="draft")
    assert ap.send_approved() is None
    assert [(s["reply_to_id"], s["text"]) for s in sender.sent] == [("r1", "Draft answer."), ("r2", "Edited answer.")]
    rows = (client.dir / "campaigns" / SLUG / "replies.jsonl").read_text().splitlines()
    assert rows[-1] == "not json"                                    # lines it cannot read are kept
    statuses = [json.loads(x)["status"] for x in rows[:-1]]
    assert statuses == ["sent", "sent", "draft", "approved"]         # LinkedIn waits for its sender
    auto = json.loads((client.dir / "autonomy.json").read_text())["replies"]
    assert auto["approved_unchanged"] == 1 and auto["approved_edited"] == 1 and auto["threshold"] == 20


def test_an_approved_linkedin_reply_goes_through_the_channel_sender(client, settings, campaign_icp, monkeypatch):
    _live(client, settings, campaign_icp)
    _write_rows(client, [_draft(1, channel="linkedin")])
    got = []
    monkeypatch.setitem(approvals.CHANNEL_SENDERS, "linkedin", lambda ap, c, row, text: got.append((c, text)))
    _ap(client, settings, FakeLLM({}), ReplySender(), None, reply_mode="draft").send_approved()
    assert got == [(SLUG, "Draft answer.")]
    assert json.loads((client.dir / "campaigns" / SLUG / "replies.jsonl").read_text().splitlines()[0])["status"] == "sent"


def test_a_failed_send_is_marked(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    row = _draft(1)
    row.pop("eaccount")
    _write_rows(client, [row])
    ap = _ap(client, settings, FakeLLM({}), ReplySender(), None, reply_mode="draft")
    ap.send_approved()
    got = json.loads((client.dir / "campaigns" / SLUG / "replies.jsonl").read_text().splitlines()[0])
    assert got["status"] == "send_failed" and "inbox" in got["send_error"]


def test_the_reply_handler_is_promoted_after_enough_unchanged_approvals(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    (client.dir / "autopilot.json").write_text(json.dumps({"enabled": True, "agents": {"reply_handler": "ask"}}))
    (client.dir / "autonomy.json").write_text(json.dumps({"replies": {"approved_unchanged": 19, "approved_edited": 3,
                                                                      "promoted_at": "", "threshold": 20}}))
    _write_rows(client, [_draft(1)])
    ap = _ap(client, settings, FakeLLM({}), ReplySender(), None, reply_mode="draft")
    ap.send_approved()
    assert ap.cfg.reply_mode == "send"
    saved = json.loads((client.dir / "autopilot.json").read_text())
    assert saved["agents"]["reply_handler"] == "auto" and saved["reply_mode"] == "send" and saved["enabled"] is True
    assert json.loads((client.dir / "autonomy.json").read_text())["replies"]["promoted_at"]
    chat = [json.loads(x) for x in (client.dir / "chat" / "outbox.jsonl").read_text().splitlines()]
    assert chat[-1]["from"] == "nova" and "pricing" in chat[-1]["text"]

    # After promotion a sensitive reply still waits for a person.
    sender = ReplySender(replies=[reply(5, "What does it cost for 40 entities?")])
    llm = FakeLLM({"ReplyDecisions": [ReplyDecisions(decisions=[decision(
        reply_id="r5", category="question", answer="It depends.", sensitive="pricing")])]})
    _ap(client, settings, llm, sender, None).replies()
    assert sender.sent == []


def test_no_promotion_when_too_many_drafts_were_edited_or_it_is_switched_off(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    (client.dir / "autonomy.json").write_text(json.dumps({"replies": {"approved_unchanged": 30, "approved_edited": 10}}))
    ap = _ap(client, settings, FakeLLM({}), ReplySender(), None, reply_mode="draft")
    assert approvals.maybe_promote(ap) is False                         # 25% edited
    (client.dir / "autonomy.json").write_text(json.dumps({"replies": {"approved_unchanged": 30, "approved_edited": 0}}))
    off = _ap(client, settings, FakeLLM({}), ReplySender(), None, reply_mode="draft", reply_auto_promote=False)
    assert approvals.maybe_promote(off) is False
    assert approvals.maybe_promote(ap) is True


def test_an_approved_row_wakes_a_switched_off_autopilot(client, settings, campaign_icp, monkeypatch):
    _live(client, settings, campaign_icp)
    (client.dir / "campaigns" / SLUG / "replies.jsonl").write_text(json.dumps(_draft(1)) + "\n")
    monkeypatch.setattr(Autopilot, "live_campaigns", lambda self: [])   # nothing live: only the approval is work
    sender = ReplySender()
    Autopilot(make_pipe(client, settings, FakeLLM({}), sender=sender), cfg(enabled=False, reply_mode="draft"),
              wallclock=lambda: MON_NOON).run()
    assert [s["reply_to_id"] for s in sender.sent] == ["r1"]
    assert approvals.has_approved(client.dir) is False


# --------------------------------------------------------------------------- analyst and weekly report
def test_the_analyst_judges_on_meetings_and_cost(client, settings, campaign_icp):
    from gtm.providers.base import CampaignStats
    from gtm.schemas import PerformanceReport
    _live(client, settings, campaign_icp)
    _book(client, MON_NOON + timedelta(days=2))
    sender = ReplySender(stats=CampaignStats(sent=600, replies=6))
    # the Analyst only runs at a test checkpoint: every version has its sample and the wait is over
    sender.step_stats = lambda cid: [{"step": 0, "variant": v, "sent": 300, "replies": 3} for v in range(5)]
    llm = FakeLLM({"PerformanceReport": [PerformanceReport(summary="ok", verdicts=[], learnings=[],
                                                           next_campaign_ideas=[])]})
    ap = _ap(client, settings, llm, sender, None)
    cs = ap._campaign(SLUG)
    cs.sample_at = "2026-01-05T00:00:00+00:00"
    ap._put(SLUG, cs)
    ap.state.setdefault("spend", {"days": {}, "campaigns": {}})["campaigns"] = {SLUG: 12.5}
    ap.analyze()
    prompt = llm.calls[0][1]
    assert "meetings_booked: 1" in prompt and "cost_per_meeting_usd: 12.5" in prompt


def test_weekly_report_shape_due_and_nova_summary(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    _book(client, MON_NOON + timedelta(days=2))
    book = MeetingBook(client.dir)
    book.meetings[0]["booked_at"] = (MON_NOON - timedelta(days=1)).isoformat()
    book.save()
    (client.dir / "campaigns" / SLUG / "replies.jsonl").write_text("".join(json.dumps(r) + "\n" for r in [
        {"reply_id": "a", "at": "2026-12-12T10:00:00Z", "category": "interested", "status": "answered"},
        {"reply_id": "b", "at": "2026-12-13T10:00:00Z", "category": "out_of_office", "status": "logged"},
        {"reply_id": "c", "at": "2026-12-13T11:00:00Z", "category": "question", "status": "draft",
         "channel": "linkedin"}]))
    (client.dir / "campaigns" / SLUG / "linkedin_state.json").write_text(json.dumps({
        "pat@acme.com": {"stage": "accepted", "invited_at": "2026-12-10T10:00:00Z",
                         "accepted_at": "2026-12-12T10:00:00Z"}}))
    status = client.dir / "autopilot" / "status.json"
    status.parent.mkdir(parents=True, exist_ok=True)
    status.write_text(json.dumps({"spend": {"days": {"2026-12-01": 9.0, "2026-12-10": 3.0, "2026-12-13": 1.0},
                                            "campaigns": {SLUG: 20.0}}}))
    assert weekly.due(client.dir, MON_NOON) is True                    # a Monday, never sent
    assert weekly.due(client.dir, MON_NOON + timedelta(days=1)) is False
    ap = _ap(client, settings, FakeLLM({}), ReplySender(), None)
    ap.weekly_report()
    r = json.loads((client.dir / "reports" / "weekly-latest.json").read_text())
    assert (client.dir / "reports" / "weekly-2026-12-14.md").exists()
    assert r["meetings_booked"] == 1 and r["replies"] == 2 and r["positive"] == 2
    assert r["cost_usd"] == 4.0 and r["cost_per_meeting"] == 4.0 and r["emailed"] is False
    assert r["linkedin"] == {"invites": 1, "accepted": 1, "messages": 0, "replies": 1}
    assert r["by_campaign"][0]["campaign"] == SLUG and r["by_campaign"][0]["cost_per_meeting_to_date"] == 20.0
    assert set(r) >= {"period", "meetings_booked", "held", "no_shows", "replies", "positive", "cost_usd",
                      "cost_per_meeting", "by_campaign", "linkedin", "highlights", "emailed"}
    chat = [json.loads(x) for x in (client.dir / "chat" / "outbox.jsonl").read_text().splitlines()]
    assert chat[-1]["from"] == "nova" and "1 meetings booked" in chat[-1]["text"]
    assert weekly.due(client.dir, MON_NOON + timedelta(hours=3)) is False     # once a day
    assert weekly.due(client.dir, MON_NOON + timedelta(days=7)) is True
    assert weekly.due(client.dir, MON_NOON + timedelta(days=4)) is False


def test_weekly_report_without_linkedin_has_zeros(tmp_path):
    r = weekly.build(tmp_path, MON_NOON)
    assert r["linkedin"] == {"invites": 0, "accepted": 0, "messages": 0, "replies": 0}
    assert r["cost_per_meeting"] is None and r["meetings_booked"] == 0


def test_weekly_rewrite_keeps_the_apps_sent_marker(tmp_path):
    import json
    from datetime import datetime, timezone
    from gtm import weekly
    at = datetime(2027, 1, 4, 9, tzinfo=timezone.utc)
    first = weekly.write(tmp_path, at)
    latest = tmp_path / "reports" / "weekly-latest.json"
    data = json.loads(latest.read_text())
    data.update(emailed=True, emailed_to="c@x.com")
    latest.write_text(json.dumps(data))
    again = weekly.write(tmp_path, at)
    assert again["period"] == first["period"] and again["emailed"] is True and again["emailed_to"] == "c@x.com"
    later = weekly.write(tmp_path, datetime(2027, 1, 11, 9, tzinfo=timezone.utc))
    assert later["emailed"] is False
