"""Sending-domain checks (SPF / DMARC / DKIM), the new-mailbox ramp and the per-domain daily cap."""

import random
from datetime import UTC, datetime, timedelta

from conftest import make_sequence
from test_native_sender import TUE_10AM_DETROIT, FakeImap, FakeSmtp, leads

from gtm.domain_auth import DomainChecks, LookupFailed, check_domain
from gtm.operator import build_campaign
from gtm.providers.native import (
    RAMP_FULL_DAYS,
    RAMP_START,
    Mailbox,
    NativeSender,
    ramp_limit,
)
from gtm.schemas import CampaignBrief

GOOD = {
    "good.com": ["v=spf1 include:_spf.google.com ~all", "google-site-verification=x"],
    "_dmarc.good.com": ["v=DMARC1; p=none; rua=mailto:d@good.com"],
    "google._domainkey.good.com": ["v=DKIM1; k=rsa; p=MIIBIjAN"],
}


def resolver(records: dict, fail: set[str] = frozenset()):
    def txt(name):
        if name in fail:
            raise LookupFailed("timeout")
        return records.get(name)
    return txt


def test_a_well_set_up_domain_passes():
    c = check_domain("Good.com", resolver(GOOD))
    assert c.ok and c.spf and c.dmarc and c.dkim and c.dkim_selector == "google" and not c.problems


def test_no_spf_or_no_dmarc_stops_the_domain():
    no_spf = {k: v for k, v in GOOD.items() if k != "good.com"}
    c = check_domain("good.com", resolver(no_spf))
    assert not c.ok and c.spf is False and "no SPF record" in c.problems[0]
    no_dmarc = {k: v for k, v in GOOD.items() if not k.startswith("_dmarc")}
    c = check_domain("good.com", resolver(no_dmarc))
    assert not c.ok and c.dmarc is False


def test_two_spf_records_fail_and_missing_dkim_only_warns():
    recs = {**GOOD, "good.com": ["v=spf1 -all", "v=spf1 include:x ~all"]}
    assert check_domain("good.com", resolver(recs)).spf is False
    no_dkim = {k: v for k, v in GOOD.items() if "_domainkey" not in k}
    c = check_domain("good.com", resolver(no_dkim))
    assert c.ok and c.dkim is False and any("DKIM" in w for w in c.warnings)


def test_a_dns_error_is_unknown_not_a_failure():
    c = check_domain("good.com", resolver({}, fail={"good.com", "_dmarc.good.com"}))
    assert c.ok and c.spf is None and c.dmarc is None and len(c.warnings) >= 2


def test_checks_are_cached_and_a_lookup_failure_keeps_the_last_answer(tmp_path):
    now = {"t": datetime(2026, 12, 1, tzinfo=UTC)}
    calls = []
    bad = {k: v for k, v in GOOD.items() if k != "good.com"}

    def txt(name):
        calls.append(name)
        return resolver(bad)(name)
    checks = DomainChecks(tmp_path, txt, clock=lambda: now["t"])
    assert checks.blocked({"good.com"}) == {"good.com": ["good.com has no SPF record (a TXT record starting v=spf1)"]}
    n = len(calls)
    checks.blocked({"good.com"})
    assert len(calls) == n                                   # cached for RECHECK_HOURS
    now["t"] += timedelta(hours=13)
    checks.txt = resolver({}, fail={"good.com", "_dmarc.good.com"})
    assert "good.com" in checks.blocked({"good.com"})        # DNS down: the earlier "no SPF" still holds
    now["t"] += timedelta(hours=13)
    checks.txt = resolver(GOOD)
    assert checks.blocked({"good.com"}) == {}                # fixed: sends again


def test_every_new_mailbox_ramps_up_over_two_weeks():
    box = Mailbox(email="a@x.com", daily_limit=30, warmup_score=95)
    start = datetime(2026, 12, 1, tzinfo=UTC)
    assert ramp_limit(box, {}, start) == RAMP_START
    s = {"first_send_at": start.isoformat()}
    assert ramp_limit(box, s, start + timedelta(days=7)) == RAMP_START + (30 - RAMP_START) * 7 // RAMP_FULL_DAYS
    assert ramp_limit(box, s, start + timedelta(days=RAMP_FULL_DAYS)) == 30
    unknown = Mailbox(email="b@x.com", daily_limit=30, warmup_score=None)
    assert ramp_limit(unknown, s, start + timedelta(days=7)) <= ramp_limit(box, s, start + timedelta(days=7))


def _sender(tmp_path, boxes, **kw):
    clock = {"t": TUE_10AM_DETROIT}
    smtp = FakeSmtp()
    s = NativeSender(tmp_path / "native", boxes, smtp=smtp, imap=FakeImap(), clock=lambda: clock["t"],
                     rng=random.Random(1), **kw)
    payload = build_campaign(name="c", seq=make_sequence(), brief=CampaignBrief(name="c", goal="g", offer_or_lead_magnet="o"),
                             senders=[b.email for b in boxes], daily_limit=100)
    cid = s.create_campaign(payload)
    s.add_leads(cid, leads(20))
    s.activate(cid)
    return s, smtp, clock


def test_a_domain_without_spf_does_not_send_and_shows_a_warning(tmp_path):
    boxes = [Mailbox(email="dana@bad.com", password="x", smtp_host="s", imap_host="i", daily_limit=3, warmup_score=95),
             Mailbox(email="sam@good.com", password="x", smtp_host="s", imap_host="i", daily_limit=3, warmup_score=95)]
    recs = {**GOOD, "_dmarc.bad.com": ["v=DMARC1; p=none"]}
    s, smtp, _ = _sender(tmp_path, boxes, domain_checks=DomainChecks(tmp_path / "native", resolver(recs)))
    s.tick()
    assert [e for e, _ in smtp.sent] == ["sam@good.com"]
    assert any("bad.com is not sending" in w for w in s.mailbox_health()["warnings"])


def test_the_per_domain_cap_holds_across_mailboxes(tmp_path):
    boxes = [Mailbox(email=f"m{i}@good.com", password="x", smtp_host="s", imap_host="i", daily_limit=3, warmup_score=95)
             for i in range(3)]
    s, smtp, clock = _sender(tmp_path, boxes, domain_daily_cap=4)
    for _ in range(6):
        s.tick()
        clock["t"] += timedelta(minutes=16)
    assert len(smtp.sent) == 4
