import json
import random
import smtplib
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from conftest import make_sequence
from test_native_sender import BOXES, TUE_10AM_DETROIT, FakeImap, FakeSmtp, _incoming, leads

from gtm import placement, worker_env
from gtm.autopilot import RunReport
from gtm.config import Caps
from gtm.operator import build_campaign
from gtm.providers.native import NativeSender, parse_return_date
from gtm.schemas import CampaignBrief

DANA, SAM = BOXES[0].email, BOXES[1].email


class AuthFailSmtp(FakeSmtp):
    def __init__(self, bad: str):
        super().__init__()
        self.bad = bad

    def send(self, box, msg):
        if box.email == self.bad:
            raise smtplib.SMTPAuthenticationError(535, b"5.7.8 Username and Password not accepted")
        super().send(box, msg)


def make(tmp_path, smtp=None, caps=None, seed_imap=None):
    clock = {"t": TUE_10AM_DETROIT}
    imap = FakeImap()
    smtp = smtp or FakeSmtp()
    s = NativeSender(tmp_path / "native", BOXES, smtp=smtp, imap=imap, clock=lambda: clock["t"],
                     rng=random.Random(1), caps=caps, seed_imap=seed_imap)
    payload = build_campaign(name="c", seq=make_sequence(), brief=CampaignBrief(name="c", goal="g",
                                                                                 offer_or_lead_magnet="o"),
                             senders=[b.email for b in BOXES], daily_limit=6)
    cid = s.create_campaign(payload)
    return s, cid, smtp, imap, clock


def _status(s, box):
    return json.loads((s.dir / "mailboxes.json").read_text()).get(box, {}).get("status", "active")


def test_new_leads_go_to_the_least_loaded_healthy_mailbox(tmp_path):
    s, cid, *_ = make(tmp_path)
    s.add_leads(cid, leads(4))
    boxes = [e["mailbox"] for e in s._load(cid)["leads"].values()]
    assert boxes.count(DANA) == 2 and boxes.count(SAM) == 2
    s.rest(DANA, "test")
    more = [{**lead, "email": f"n{i}@x{i}.com"} for i, lead in enumerate(leads(2))]
    s.add_leads(cid, more)
    assert all(s._load(cid)["leads"][f"n{i}@x{i}.com"]["mailbox"] == SAM for i in range(2))


def test_a_mailbox_with_too_many_bounces_rests_and_its_new_leads_move(tmp_path):
    s, cid, smtp, imap, clock = make(tmp_path, caps=Caps(min_sends_for_rates=2))
    s.add_leads(cid, leads(6))
    c = s._load(cid)
    dana = [a for a, e in c["leads"].items() if e["mailbox"] == DANA]
    for a in dana[:2]:                                       # two sent from Dana, one bounced
        c["leads"][a]["message_ids"] = ["<m@x>"]
        c["leads"][a]["step"] = 1
    c["leads"][dana[0]]["status"] = "bounced"
    s._store(c)
    s.activate(cid)
    s.tick()
    state = json.loads((s.dir / "mailboxes.json").read_text())[DANA]
    assert state["status"] == "resting" and "bounce rate" in state["reason"] and state["rest_until"]
    c = s._load(cid)
    assert c["leads"][dana[2]]["mailbox"] == SAM and c["leads"][dana[2]]["moved_from"] == [DANA]   # first email moved
    assert c["leads"][dana[1]]["mailbox"] == DANA                                            # follow-up waits
    assert all(m["From"].endswith("getnorthwind.com>") and DANA not in m["From"] for _, m in smtp.sent)
    clock["t"] += timedelta(hours=73)                        # the rest is over; old bounces are not judged again
    s.tick()
    assert _status(s, DANA) == "active"


def test_repeated_sign_in_failures_suspend_the_mailbox_and_move_its_leads(tmp_path):
    s, cid, smtp, imap, clock = make(tmp_path, smtp=AuthFailSmtp(DANA))
    s.add_leads(cid, leads(4))
    s.activate(cid)
    for _ in range(3):
        s.tick()
        clock["t"] += timedelta(minutes=16)
    assert _status(s, DANA) == "suspended"
    assert all(e["mailbox"] == SAM for e in s._load(cid)["leads"].values() if e["status"] == "active")
    health = s.mailbox_health()
    assert health["healthy"] == 1 and any("only 1 healthy" in w for w in health["warnings"])
    assert any("suspended" in w for w in health["warnings"])
    assert [a.email for a in s.list_accounts() if not a.active] == [DANA]
    smtp.bad = ""                                            # the password was fixed
    clock["t"] += timedelta(hours=25)
    s.tick()
    assert _status(s, DANA) == "active"


def test_spare_capacity_warning(tmp_path):
    s, cid, *_ = make(tmp_path)
    s.activate(cid)
    s.set_daily_limit(cid, 4)                                 # 6 a day across both mailboxes, 4 planned
    assert s.mailbox_health()["warnings"] == []
    s.set_daily_limit(cid, 6)                                 # both mailboxes fully planned
    assert any("spare" in w for w in s.mailbox_health()["warnings"])


def test_parse_return_date():
    today = date(2026, 12, 17)
    assert parse_return_date("I am out of the office until January 5th, back on the 6th.", today) == date(2027, 1, 5)
    assert parse_return_date("Back on 2026-12-28", today) == date(2026, 12, 28)
    assert parse_return_date("Returning 12/22", today) == date(2026, 12, 22)
    assert parse_return_date("Ich bin ab 7 Jan wieder da", today) == date(2027, 1, 7)
    assert parse_return_date("Away for a while.", today) is None


def test_an_auto_reply_carries_its_return_date_and_a_lead_can_be_held(tmp_path):
    s, cid, smtp, imap, clock = make(tmp_path)
    s.add_leads(cid, leads(1))
    s.activate(cid)
    s.tick()
    imap.inbox[DANA] = [_incoming("P0 <p0@co0.com>", DANA, "Out of office", "Back on January 5.",
                                  Auto_Submitted="auto-replied")]
    s.tick()
    [r] = s.list_replies(cid)
    assert r["return_date"] == "2027-01-05"
    until = clock["t"] + timedelta(days=20)
    assert s.pause_lead(cid, "p0@co0.com", until) is True
    clock["t"] += timedelta(days=5)
    s.tick()
    assert len(smtp.sent) == 1                                # step 2 waits until they are back


class FakeSeedImap:
    def __init__(self, where):
        self.where = where                                    # mailbox -> "inbox" | "spam" | None
        self.tokens = {}

    def locate(self, seed, token):
        box = self.tokens.get(token)
        return self.where.get(box)


def test_placement_test_sends_then_checks_and_rests_spam_mailboxes(tmp_path):
    seeds_raw = json.dumps([{"email": "seed@gmail.com", "password": "pw", "smtp_host": "s", "imap_host": "i"}])
    from gtm.providers.native import mailboxes_from_json
    seeds = mailboxes_from_json(seeds_raw)
    imap = FakeSeedImap({DANA: "spam", SAM: "inbox"})
    s, cid, smtp, _, clock = make(tmp_path, seed_imap=imap)
    did, data = placement.step(s, seeds)
    assert did == "sent" and set(data["tests"]) == {DANA, SAM}
    assert [m["To"] for _, m in smtp.sent] == ["seed@gmail.com", "seed@gmail.com"]
    assert all(t["token"] in m["Subject"] for (_, m), t in zip(smtp.sent, data["tests"].values()))
    imap.tokens = {t["token"]: box for box, t in data["tests"].items()}
    assert placement.step(s, seeds)[0] == "waiting"          # too soon to look
    clock["t"] += timedelta(minutes=15)
    did, results = placement.step(s, seeds)
    assert did == "checked" and results == {DANA: "spam", SAM: "inbox"}
    saved = json.loads((s.dir / "placement.json").read_text())
    assert saved[DANA]["result"] == "spam" and saved[DANA]["seed"] == "seed@gmail.com" and saved[SAM]["tested_at"]
    assert _status(s, DANA) == "resting" and _status(s, SAM) == "active"
    assert placement.step(s, seeds)[0] == "nothing"          # weekly
    clock["t"] += timedelta(days=8)
    assert placement.step(s, seeds)[0] == "sent"


def test_a_test_that_has_not_arrived_waits_then_counts_as_missing(tmp_path):
    from gtm.providers.native import mailboxes_from_json
    seeds = mailboxes_from_json(json.dumps([{"email": "seed@outlook.com", "password": "pw", "smtp_host": "s",
                                             "imap_host": "i"}]))
    s, cid, smtp, _, clock = make(tmp_path, seed_imap=FakeSeedImap({}))
    placement.send_tests(s, seeds)
    clock["t"] += timedelta(minutes=15)
    assert placement.check_tests(s, seeds) == {}
    clock["t"] += timedelta(hours=25)
    assert placement.check_tests(s, seeds) == {DANA: "missing", SAM: "missing"}
    assert not (s.dir / "placement_pending.json").exists()


def _ap(sender, client="northwind"):
    return SimpleNamespace(_sender=lambda: sender, report=RunReport(), store=SimpleNamespace(client=client))


def test_before_launch_warns_without_seeds_and_tests_with_them(tmp_path, monkeypatch):
    s, *_ = make(tmp_path)
    monkeypatch.delenv("SEED_MAILBOXES", raising=False)
    ap = _ap(s)
    placement.before_launch(ap)
    assert any("SEED_MAILBOXES" in w for w in ap.report.waiting) and ap.report.actions == []
    monkeypatch.setenv("SEED_MAILBOXES", json.dumps([{"email": "seed@gmail.com", "password": "pw",
                                                      "smtp_host": "s", "imap_host": "i"}]))
    placement.before_launch(ap)
    assert placement.pending(s)["tests"] and "placement tests" in ap.report.actions[0]


def test_seed_mailbox_passwords_are_masked_in_the_job_log():
    values = {"SEED_MAILBOXES": json.dumps([{"email": "seed@gmail.com", "password": "seedpw1"}]),
              "MAILBOXES": json.dumps([{"email": "a@b.com", "password": "pw2"}])}
    masked = worker_env.masks(values)
    assert "seedpw1" in masked and "pw2" in masked and values["SEED_MAILBOXES"] in masked


@pytest.mark.parametrize("err,auth", [(smtplib.SMTPAuthenticationError(535, b"bad"), True),
                                      (OSError("connection refused"), False),
                                      (Exception("b'[AUTHENTICATIONFAILED] Invalid credentials'"), True)])
def test_is_auth_error(err, auth):
    from gtm.providers.native import is_auth_error
    assert is_auth_error(err) is auth


def test_pretty_printed_mailbox_lists_reach_the_job_on_one_line(monkeypatch):
    pretty = json.dumps([{"email": "seed@gmail.com", "password": "seedpw1"}], indent=2)
    monkeypatch.setattr(worker_env, "call", lambda action: {"keys": [
        {"name": "SEED_MAILBOXES", "value": pretty}, {"name": "OTHER_KEY", "value": "a\nb"}]})
    got = worker_env.fetch()
    assert json.loads(got["SEED_MAILBOXES"]) == json.loads(pretty) and "\n" not in got["SEED_MAILBOXES"]
    assert "OTHER_KEY" not in got
