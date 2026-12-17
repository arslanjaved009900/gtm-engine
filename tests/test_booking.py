import json
from datetime import datetime, timedelta, timezone

import httpx2 as httpx
from conftest import FakeLLM
from test_autopilot import SLUG, ReplySender, _live, cfg, client, make_pipe, reply  # noqa: F401 (fixture)

from gtm.autopilot import Autopilot
from gtm.booking import (BookingRules, GoogleCalendar, MeetingBook, MicrosoftCalendar, Slot, find_slots,
                         mentions_times)
from gtm.crm import Pipeline as Deals
from gtm.schemas import ReplyDecision, ReplyDecisions

UTC = timezone.utc
MON_NOON = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)      # 07:00 in New York


def rules(**kw) -> BookingRules:
    return BookingRules(**{"enabled": True, "host_timezone": "America/New_York", **kw})


def test_slots_respect_notice_hours_buffer_and_weekends():
    busy = [(datetime(2026, 12, 15, 14, 0, tzinfo=UTC), datetime(2026, 12, 15, 15, 0, tzinfo=UTC))]  # Tue 9-10 NY
    slots = find_slots(busy, rules(), now_at=MON_NOON, minutes=30, count=10)
    assert slots, "expected free slots"
    for s in slots:
        local = s.start.astimezone(__import__("zoneinfo").ZoneInfo("America/New_York"))
        assert local.weekday() < 5 and 9 <= local.hour < 17
        assert s.start >= MON_NOON + timedelta(hours=18)                         # minimum notice
        assert not (s.start < busy[0][1] + timedelta(minutes=15) and busy[0][0] - timedelta(minutes=15) < s.end)
    assert len({s.start.date() for s in slots[:3]}) == 3                        # spread over days first


def test_slots_fit_the_leads_hours():
    # A lead in London: a New York 15:00 slot is 20:00 there, outside 08:30-18:00.
    for s in find_slots([], rules(), now_at=MON_NOON, minutes=30, lead_tz="Europe/London", count=20):
        london = s.start.astimezone(__import__("zoneinfo").ZoneInfo("Europe/London"))
        assert (london.hour, london.minute) >= (8, 30) and london.hour < 18


def test_full_days_are_skipped():
    day = [(datetime(2026, 12, 15, h, 0, tzinfo=UTC), datetime(2026, 12, 15, h, 15, tzinfo=UTC)) for h in (13, 15, 17, 19)]
    slots = find_slots(day, rules(max_meetings_per_day=4), now_at=MON_NOON, minutes=30, count=10)
    assert all(s.start.date() != datetime(2026, 12, 15).date() for s in slots)


def test_mentions_times():
    assert mentions_times("How about Tuesday at 3pm?")
    assert mentions_times("Does 14:30 work?")
    assert not mentions_times("Happy to find a time that suits you.")


def _mock(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_google_calendar_busy_and_book():
    calls = []

    def handler(request):
        calls.append((request.method, str(request.url)))
        if "oauth2" in str(request.url):
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        assert request.headers["authorization"] == "Bearer tok"
        if request.url.path.endswith("/freeBusy"):
            return httpx.Response(200, json={"calendars": {"primary": {"busy": [
                {"start": "2026-12-15T14:00:00Z", "end": "2026-12-15T15:00:00Z"}]}}})
        body = json.loads(request.content)
        assert body["attendees"] == [{"email": "pat@acme.com"}] and "conferenceData" in body
        assert "sendUpdates=all" in str(request.url)
        return httpx.Response(200, json={"id": "ev1", "hangoutLink": "https://meet.google.com/x"})

    cal = GoogleCalendar("id", "secret", "refresh", http=_mock(handler))
    assert cal.busy(MON_NOON, MON_NOON + timedelta(days=2)) == [
        (datetime(2026, 12, 15, 14, tzinfo=UTC), datetime(2026, 12, 15, 15, tzinfo=UTC))]
    slot = Slot(datetime(2026, 12, 16, 15, tzinfo=UTC), datetime(2026, 12, 16, 15, 30, tzinfo=UTC))
    assert cal.book(slot, title="Intro", description="d", attendee="pat@acme.com") == {
        "event_id": "ev1", "link": "https://meet.google.com/x"}
    assert sum("oauth2" in u for _, u in calls) == 1                              # token reused


def test_microsoft_calendar_busy_skips_free_items_and_books_teams():
    def handler(request):
        if "login.microsoftonline.com" in str(request.url):
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        if request.url.path.endswith("/getSchedule"):
            return httpx.Response(200, json={"value": [{"scheduleItems": [
                {"status": "busy", "start": {"dateTime": "2026-12-15T14:00:00.0000000"},
                 "end": {"dateTime": "2026-12-15T15:00:00.0000000"}},
                {"status": "free", "start": {"dateTime": "2026-12-15T16:00:00.0000000"},
                 "end": {"dateTime": "2026-12-15T17:00:00.0000000"}}]}]})
        body = json.loads(request.content)
        assert body["isOnlineMeeting"] is True
        return httpx.Response(200, json={"id": "ev2", "onlineMeeting": {"joinUrl": "https://teams/x"}})

    cal = MicrosoftCalendar("id", "secret", "refresh", mailbox="dana@northwind.example", http=_mock(handler))
    assert cal.busy(MON_NOON, MON_NOON + timedelta(days=2)) == [
        (datetime(2026, 12, 15, 14, tzinfo=UTC), datetime(2026, 12, 15, 15, tzinfo=UTC))]
    slot = Slot(datetime(2026, 12, 16, 15, tzinfo=UTC), datetime(2026, 12, 16, 15, 30, tzinfo=UTC))
    assert cal.book(slot, title="t", description="d", attendee="pat@acme.com")["link"] == "https://teams/x"


class FakeCalendar:
    def __init__(self, busy=(), fail=False):
        self._busy, self.fail, self.booked = list(busy), fail, []

    def busy(self, start, end):
        return [(a, b) for a, b in self._busy if a < end and start < b]

    def book(self, slot, *, title, description, attendee):
        if self.fail:
            raise RuntimeError("calendar down")
        self.booked.append((slot, attendee))
        self._busy.append((slot.start, slot.end))
        return {"event_id": "ev", "link": "https://meet"}


def decision(**kw) -> ReplyDecision:
    return ReplyDecision(**{"reply_id": "r1", "category": "interested", "summary": "wants to talk",
                            "answer": "Great.\n\nDana", "needs_human": False, "follow_up_days": 0,
                            "referred_contact": "", "offered_slot_ids": [], "book_slot_id": "", "unanswered_question": "", **kw})


def _ap(client, settings, llm, sender, calendar, **kw):
    return Autopilot(make_pipe(client, settings, llm, sender=sender),
                     cfg(reply_mode="send", booking=rules(), **kw), calendar=calendar, wallclock=lambda: MON_NOON)


def test_offers_real_slots_then_books_the_accepted_one(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    cal = FakeCalendar()
    # Run 1: the model sees real free slots and offers two of them.
    sender = ReplySender(replies=[reply(1, "Sure, let's talk.")])

    class Offer(FakeLLM):
        def structured(self, *, system, prompt, schema, effort):
            self.calls.append((schema.__name__, prompt))
            ids = [line.split("slot_id: ")[1].strip() for line in prompt.splitlines() if "slot_id: " in line]
            assert ids, "free slots should be in the prompt"
            return ReplyDecisions(decisions=[decision(answer="How about these?", offered_slot_ids=ids[:2])])

    ap = _ap(client, settings, Offer({}), sender, cal)
    ap.replies()
    offered = MeetingBook(client.dir).offered("pat@acme.com", 72)
    assert len(offered) == 2 and [s["reply_to_id"] for s in sender.sent] == ["r1"]

    # Run 2: the lead picks the first offered slot; it is booked and the confirmation is sent.
    sender2 = ReplySender(replies=[reply(2, "The first one works.")])
    chosen = offered[0].id
    llm2 = FakeLLM({"ReplyDecisions": [ReplyDecisions(decisions=[decision(
        reply_id="r2", answer="Booked, invite on its way.", book_slot_id=chosen)])]})
    _ap(client, settings, llm2, sender2, cal).replies()
    assert [a for _, a in cal.booked] == ["pat@acme.com"] and cal.booked[0][0].id == chosen
    assert MeetingBook(client.dir).booked("pat@acme.com")["status"] == "booked"
    assert Deals(client.dir).deals["pat@acme.com"]["stage"] == "meeting_booked"
    assert [s["reply_to_id"] for s in sender2.sent] == ["r2"]


def test_a_slot_taken_meanwhile_is_not_confirmed(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    slot = find_slots([], rules(), now_at=MON_NOON, minutes=20)[0]
    MeetingBook(client.dir).offer("pat@acme.com", [slot])
    cal = FakeCalendar(busy=[(slot.start, slot.end)])                 # someone else took it
    sender = ReplySender(replies=[reply(1, "First one please")])
    llm = FakeLLM({"ReplyDecisions": [ReplyDecisions(decisions=[decision(book_slot_id=slot.id)])]})
    _ap(client, settings, llm, sender, cal).replies()
    assert cal.booked == [] and sender.sent == []                     # drafted for a person, nothing confirmed
    row = json.loads((client.dir / "campaigns" / SLUG / "replies.jsonl").read_text().splitlines()[0])
    assert row["status"] == "draft" and "person" in row["booking"]


def test_a_failed_booking_is_never_confirmed(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    slot = find_slots([], rules(), now_at=MON_NOON, minutes=20)[0]
    MeetingBook(client.dir).offer("pat@acme.com", [slot])
    sender = ReplySender(replies=[reply(1, "First one please")])
    llm = FakeLLM({"ReplyDecisions": [ReplyDecisions(decisions=[decision(book_slot_id=slot.id)])]})
    _ap(client, settings, llm, sender, FakeCalendar(fail=True)).replies()
    assert sender.sent == []


def test_without_a_calendar_invented_times_wait_for_a_person(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    sender = ReplySender(replies=[reply(1, "Sure")])
    llm = FakeLLM({"ReplyDecisions": [ReplyDecisions(decisions=[decision(answer="Does Tuesday at 2pm work?")])]})
    Autopilot(make_pipe(client, settings, llm, sender=sender), cfg(reply_mode="send"),
              wallclock=lambda: MON_NOON).replies()
    assert sender.sent == []
    assert "calendar_connected: false" in llm.calls[0][1]


def test_offering_a_time_that_is_not_free_waits_for_a_person(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    sender = ReplySender(replies=[reply(1, "Sure")])
    llm = FakeLLM({"ReplyDecisions": [ReplyDecisions(decisions=[decision(offered_slot_ids=["20261225T0300Z"])])]})
    _ap(client, settings, llm, sender, FakeCalendar()).replies()
    assert sender.sent == []


def test_a_reply_flagged_for_a_person_is_not_booked(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    slot = find_slots([], rules(), now_at=MON_NOON, minutes=20)[0]
    MeetingBook(client.dir).offer("pat@acme.com", [slot])
    cal = FakeCalendar()
    sender = ReplySender(replies=[reply(1, "Tuesday is fine, but your last invoice was wrong.")])
    llm = FakeLLM({"ReplyDecisions": [ReplyDecisions(decisions=[decision(book_slot_id=slot.id, needs_human=True)])]})
    _ap(client, settings, llm, sender, cal).replies()
    assert cal.booked == [] and sender.sent == []
    row = json.loads((client.dir / "campaigns" / SLUG / "replies.jsonl").read_text().splitlines()[0])
    assert "not booked" in row["booking"]


def test_booking_settings_from_a_per_client_key(monkeypatch, tmp_path):
    from gtm.autopilot import load_settings
    from gtm.store import ClientStore
    store = ClientStore(tmp_path, "acme-co")
    assert load_settings(store).booking.enabled is False
    monkeypatch.setenv("GTM_BOOKING", '{"enabled": true}')                 # a shared key turns nothing on
    assert load_settings(store).booking.enabled is False
    monkeypatch.setenv("GTM_BOOKING_ACME_CO", '{"enabled": true, "host_timezone": "Europe/London"}')
    rules = load_settings(store).booking
    assert rules.enabled and rules.host_timezone == "Europe/London"
    store.dir.mkdir(parents=True)
    (store.dir / "autopilot.json").write_text('{"booking": {"enabled": false}}')   # the page's file wins
    assert load_settings(store).booking.enabled is False


def test_connect_url_and_code_exchange():
    from urllib.parse import parse_qs, urlparse

    from gtm.booking import GOOGLE_SCOPES, connect_url, exchange_code
    q = parse_qs(urlparse(connect_url("google", "cid", "http://127.0.0.1:8765", "st")).query)
    assert q["access_type"] == ["offline"] and q["scope"] == [GOOGLE_SCOPES] and q["state"] == ["st"]
    assert "login.microsoftonline.com/org1/" in connect_url("microsoft", "cid", "http://localhost:8765", "st", "org1")

    def handler(request):
        body = parse_qs(request.content.decode())
        assert body["code"] == ["c0de"] and body["grant_type"] == ["authorization_code"]
        return httpx.Response(200, json={"access_token": "a", "refresh_token": "r3fresh"})
    assert exchange_code("google", "cid", "sec", "c0de", "http://127.0.0.1:8765", http=_mock(handler)) == "r3fresh"


def test_hours_that_cross_midnight_reach_us_leads():
    karachi = rules(host_timezone="Asia/Karachi", working_hours="18:00-02:00")
    slots = find_slots([], karachi, now_at=MON_NOON, minutes=30, lead_tz="America/New_York", count=6)
    assert slots
    from zoneinfo import ZoneInfo
    for s in slots:
        ny, khi = s.start.astimezone(ZoneInfo("America/New_York")), s.start.astimezone(ZoneInfo("Asia/Karachi"))
        assert ny.weekday() < 5 and (ny.hour, ny.minute) >= (8, 30) and s.end.astimezone(ZoneInfo("America/New_York")).hour < 18
        assert khi.hour >= 18 or khi.hour < 2
    assert not find_slots([], rules(host_timezone="Asia/Karachi"), now_at=MON_NOON, minutes=30,
                          lead_tz="America/New_York")                  # 9-5 in Karachi never meets New York
