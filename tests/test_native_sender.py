import json
import random
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

import pytest
from conftest import make_sequence

from gtm.config import Settings
from gtm.operator import build_campaign
from gtm.providers.native import Mailbox, NativeSender, classify_incoming, mailboxes_from_json, strip_quoted
from gtm.schemas import CampaignBrief

UTC = timezone.utc
TUE_10AM_DETROIT = datetime(2026, 12, 15, 15, 0, tzinfo=UTC)


class FakeSmtp:
    def __init__(self, fail=False):
        self.sent: list[tuple[str, EmailMessage]] = []
        self.fail = fail

    def send(self, box, msg):
        if self.fail:
            raise OSError("smtp down")
        self.sent.append((box.email, msg))


class FakeImap:
    def __init__(self):
        self.inbox: dict[str, list[bytes]] = {}

    def fetch_since(self, box, last_uid):
        msgs = self.inbox.get(box.email, [])
        if last_uid <= 0 and not msgs:
            return [], 0
        new = [(i + 1, raw) for i, raw in enumerate(msgs) if i + 1 > last_uid]
        return new, len(msgs)


BOXES = [Mailbox(email="dana@getnorthwind.com", name="Dana Reyes", password="x", smtp_host="s", imap_host="i",
                 daily_limit=3, warmup_score=95),
         Mailbox(email="sam@getnorthwind.com", name="Sam Ito", password="x", smtp_host="s", imap_host="i",
                 daily_limit=3, warmup_score=95)]


def leads(n):
    return [{"email": f"p{i}@co{i}.com", "first_name": f"P{i}", "last_name": "L", "company_name": f"Co{i}",
             "website": f"co{i}.com", "custom_variables": {"personal_line": f"Line {i}.", "sender_first_name": "Dana"}}
            for i in range(n)]


@pytest.fixture
def world(tmp_path):
    clock = {"t": TUE_10AM_DETROIT}
    smtp, imap = FakeSmtp(), FakeImap()
    s = NativeSender(tmp_path / "native", BOXES, smtp=smtp, imap=imap, clock=lambda: clock["t"],
                     rng=random.Random(1))
    brief = CampaignBrief(name="c", goal="g", offer_or_lead_magnet="o")
    payload = build_campaign(name="c", seq=make_sequence(), brief=brief,
                             senders=[b.email for b in BOXES], daily_limit=3)
    cid = s.create_campaign(payload)
    return s, cid, smtp, imap, clock


def test_sends_one_email_per_inbox_per_gap_with_variables_filled(world):
    s, cid, smtp, imap, clock = world
    s.add_leads(cid, leads(4))
    s.tick()
    assert smtp.sent == []                                   # paused until activated
    s.activate(cid)
    assert s.tick()["sent"] == 2                             # one per inbox
    assert s.tick()["sent"] == 0                             # the 9-15 minute gap holds
    body = smtp.sent[0][1].get_content()
    assert "{{" not in body and "P0" in body and "Line 0." in body
    assert smtp.sent[0][1]["List-Unsubscribe"].startswith("<mailto:")
    clock["t"] += timedelta(minutes=16)
    assert s.tick()["sent"] == 2


def test_daily_limit_and_window(world):
    s, cid, smtp, imap, clock = world
    s.add_leads(cid, leads(20))
    s.set_daily_limit(cid, 3)                                 # campaign total, split over 2 inboxes
    s.activate(cid)
    for _ in range(10):
        s.tick()
        clock["t"] += timedelta(minutes=16)
    assert len(smtp.sent) == 3                               # campaign cap of 3/day across both inboxes
    clock["t"] = datetime(2026, 12, 15, 3, 0, tzinfo=UTC)     # 22:00 in Detroit: outside the window
    assert s.tick()["sent"] == 0


def test_follow_up_is_threaded_after_the_delay(world):
    s, cid, smtp, imap, clock = world
    s.add_leads(cid, leads(1))
    s.activate(cid)
    s.tick()
    first = smtp.sent[0][1]
    clock["t"] += timedelta(days=1)
    s.tick()
    assert len(smtp.sent) == 1                               # step 2 waits its 3 days
    clock["t"] += timedelta(days=2)                           # Friday
    s.tick()
    second = smtp.sent[1][1]
    assert second["In-Reply-To"] == first["Message-ID"] and second["Subject"] == "Re: " + first["Subject"]


def _incoming(frm, to, subject, text, in_reply_to="", **headers):
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = frm, to, subject
    m["Message-ID"] = "<in-1@co0.com>"
    if in_reply_to:
        m["In-Reply-To"] = in_reply_to
    for k, v in headers.items():
        m[k.replace("_", "-")] = v
    m.set_content(text)
    return bytes(m)


def test_a_reply_stops_the_sequence_and_can_be_answered_in_thread(world):
    s, cid, smtp, imap, clock = world
    s.add_leads(cid, leads(1))
    s.activate(cid)
    s.tick()                                                  # first IMAP look sets the position
    first = smtp.sent[0][1]
    imap.inbox["dana@getnorthwind.com"] = [_incoming("P0 <p0@co0.com>", "dana@getnorthwind.com", "Re: x",
                                                     "Yes, tell me more.\n\nOn Tue Dana wrote:\n> hi",
                                                     in_reply_to=first["Message-ID"])]
    out = s.tick()
    assert out["replies"] == 1
    [r] = s.list_replies(cid)
    assert r["from"] == "p0@co0.com" and r["text"] == "Yes, tell me more." and r["eaccount"] == "dana@getnorthwind.com"
    clock["t"] += timedelta(days=5)
    s.tick()
    assert len(smtp.sent) == 1                               # stopped: no step 2
    s.send_reply(reply_to_id=r["id"], eaccount=r["eaccount"], subject=r["subject"], text="Great, here's more.")
    answer = smtp.sent[-1][1]
    assert answer["In-Reply-To"] == "<in-1@co0.com>" and answer["To"] == "p0@co0.com"
    assert s.campaign_stats(cid).replies == 1


def test_a_bounce_marks_the_lead_and_counts(world):
    s, cid, smtp, imap, clock = world
    s.add_leads(cid, leads(1))
    s.activate(cid)
    s.tick()
    imap.inbox["dana@getnorthwind.com"] = [_incoming("Mail Delivery Subsystem <mailer-daemon@googlemail.com>",
                                                     "dana@getnorthwind.com", "Delivery Status Notification (Failure)",
                                                     "Your message to p0@co0.com couldn't be delivered.")]
    assert s.tick()["bounces"] == 1
    assert s.campaign_stats(cid).bounced == 1


def test_an_auto_reply_is_recorded_but_does_not_stop_the_sequence(world):
    s, cid, smtp, imap, clock = world
    s.add_leads(cid, leads(1))
    s.activate(cid)
    s.tick()
    imap.inbox["dana@getnorthwind.com"] = [_incoming("P0 <p0@co0.com>", "dana@getnorthwind.com",
                                                     "Automatic reply: month-end close", "I am away until Monday.",
                                                     Auto_Submitted="auto-replied")]
    s.tick()
    [r] = s.list_replies(cid)
    assert r["auto_reply"] is True
    clock["t"] += timedelta(days=3)                           # Friday, step 2 due
    s.tick()
    assert len(smtp.sent) == 2


def test_block_and_dedupe_across_campaigns(world):
    s, cid, smtp, imap, clock = world
    s.add_leads(cid, leads(2))
    other = s.create_campaign(json.loads(json.dumps(s._load(cid)["payload"])))
    assert s.add_leads(other, leads(2))["leads_uploaded"] == 0          # one campaign per person
    s.block("co1.com")
    assert s._load(cid)["leads"]["p1@co1.com"]["status"] == "unsubscribed"
    s.activate(cid)
    s.tick()
    assert [m["To"] for _, m in smtp.sent] == ["p0@co0.com"]


def test_smtp_failure_keeps_the_lead_due(world):
    s, cid, smtp, imap, clock = world
    s.add_leads(cid, leads(1))
    s.activate(cid)
    smtp.fail = True
    assert s.tick()["errors"] >= 1
    smtp.fail = False
    clock["t"] += timedelta(minutes=10)
    assert s.tick()["sent"] == 1


def test_classify_and_strip():
    m = EmailMessage()
    m["From"], m["Subject"] = "Out <x@y.com>", "Out of office"
    m.set_content("away")
    assert classify_incoming(m) == "auto"
    assert strip_quoted("Sounds good\n\nOn Mon, Dana wrote:\n> old") == "Sounds good"


def test_factory_uses_native_sender_when_asked(monkeypatch, tmp_path):
    from gtm.providers.factory import build_providers
    monkeypatch.setenv("GTM_SENDER_NORTHWIND", "native")
    monkeypatch.setenv("INSTANTLY_API_KEY", "k")
    monkeypatch.setenv("APOLLO_API_KEY", "a")
    built = build_providers("northwind", Settings(data_dir=tmp_path))
    assert built.providers.sender is None and "MAILBOXES" in built.missing
    monkeypatch.setenv("MAILBOXES_NORTHWIND", json.dumps([{"email": "Dana@getnorthwind.com", "password": "p",
                                                           "smtp_host": "s", "imap_host": "i"}]))
    built = build_providers("northwind", Settings(data_dir=tmp_path))
    assert isinstance(built.providers.sender, NativeSender) and built.missing == []
    assert mailboxes_from_json('[{"email":"A@b.com","password":"p","smtp_host":"s","imap_host":"i","x":1}]')[0].email == "a@b.com"


def test_daily_limit_is_a_rolling_24_hours_not_the_utc_date(world):
    s, cid, smtp, imap, clock = world
    payload = s._load(cid)["payload"]
    for sch in payload["campaign_schedule"]["schedules"]:
        sch["timezone"], sch["timing"] = "America/Los_Angeles", {"from": "09:00", "to": "17:00"}
    s.update_campaign(cid, {"campaign_schedule": payload["campaign_schedule"]})
    s.add_leads(cid, leads(20))
    s.activate(cid)
    clock["t"] = datetime(2026, 12, 15, 21, 0, tzinfo=UTC)          # 13:00 in Los Angeles
    for _ in range(16):                                               # until 17:00 PT, across UTC midnight
        s.tick()
        clock["t"] += timedelta(minutes=16)
    assert len(smtp.sent) == 6                                        # 3 per inbox, not 3 more after midnight UTC


def test_unsubscribe_link_is_encoded_and_signed(tmp_path, monkeypatch):
    monkeypatch.setenv("GTM_UNSUBSCRIBE_SECRET", "s3")
    s = NativeSender(tmp_path, BOXES, smtp=FakeSmtp(), imap=FakeImap(), unsubscribe_url="https://u.example/x")
    header = s._message(BOXES[0], "jo+sales@acme.com", "hi", "body")["List-Unsubscribe"]
    assert "e=jo%2Bsales%40acme.com" in header and "t=" in header
    monkeypatch.setenv("GTM_UNSUBSCRIBE_SECRET", "other")
    assert s._message(BOXES[0], "jo+sales@acme.com", "hi", "body")["List-Unsubscribe"] != header


def test_guard_job_builds_the_native_sender_on_the_pulled_folder(monkeypatch, tmp_path):
    from gtm import guard_jobs
    monkeypatch.setenv("GTM_SENDER_NORTHWIND", "native")
    monkeypatch.setenv("MAILBOXES_NORTHWIND", '[{"email":"a@b.com","password":"p","smtp_host":"s","imap_host":"i"}]')
    sender = guard_jobs._default_sender("northwind", Settings(data_dir=tmp_path))
    assert sender.dir == tmp_path / "northwind" / "native"
