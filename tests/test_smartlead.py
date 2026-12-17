import json
import logging
from datetime import datetime, timedelta, timezone

import httpx2 as httpx
import pytest
from conftest import make_sequence

from gtm.operator import UNSUBSCRIBE_HEADER, build_campaign, build_sequences, lead_payload
from gtm.sending import GAP_SETTINGS
from gtm.providers.base import ProviderError
from gtm.providers.smartlead import Smartlead, SmartleadApi, schedule_body, sequences_body
from gtm.schemas import CampaignBrief

KEY = "sl-secret-key-123"
NOW = datetime(2026, 12, 15, 15, 0, tzinfo=timezone.utc)


class FakeSmartlead:
    """Smartlead API v1 in memory: records every call, answers the ones the adapter uses."""

    def __init__(self):
        self.calls: list[tuple[str, str, dict, object]] = []
        self.accounts = [
            {"id": 11, "from_email": "Dana@getnorthwind.com", "message_per_day": 30, "is_smtp_success": True,
             "is_imap_success": True, "warmup_details": {"status": "ACTIVE", "warmup_reputation": "97%"}},
            {"id": 12, "from_email": "sam@getnorthwind.com", "message_per_day": 30, "is_smtp_success": False,
             "is_imap_success": True, "warmup_details": {"status": "ACTIVE", "warmup_reputation": 88}}]
        self.stats = []
        self.history = {}
        self.fail_on = None

    def handler(self, req: httpx.Request) -> httpx.Response:
        params = dict(req.url.params)
        body = json.loads(req.content) if req.content else None
        path = req.url.path.removeprefix("/api/v1")
        self.calls.append((req.method, path, params, body))
        if params.get("api_key") != KEY:
            return httpx.Response(401, text="unauthorized")
        if self.fail_on and self.fail_on in path:
            return httpx.Response(400, text="bad request")
        if path == "/email-accounts/":
            off = int(params.get("offset", 0))
            return httpx.Response(200, json=self.accounts[off:off + int(params.get("limit", 100))])
        if path == "/campaigns/create":
            return httpx.Response(200, json={"ok": True, "id": 777, "name": body["name"]})
        if path == "/campaigns/777" and req.method == "GET":
            return httpx.Response(200, json={"id": 777, "scheduler_cron_value": {
                "tz": "America/Detroit", "days": [1, 2, 3, 4, 5], "startHour": "08:00", "endHour": "16:00"},
                "min_time_btwn_emails": 9, "max_leads_per_day": 40})
        if path == "/campaigns/777/sequences" and req.method == "GET":
            return httpx.Response(200, json=[{"seq_number": 1, "seq_variants": [{"id": 501}, {"id": 502}]},
                                             {"seq_number": 2, "seq_variants": [{"id": 601}, {"id": 602}]}])
        if path == "/campaigns/777/leads" and req.method == "POST":
            return httpx.Response(200, json={"ok": True, "upload_count": len(body["lead_list"]),
                                             "duplicate_count": 0, "total_leads": len(body["lead_list"])})
        if path == "/campaigns/777/analytics":
            return httpx.Response(200, json={"sent_count": "120", "unique_sent_count": "100", "bounce_count": "3",
                                             "unsubscribed_count": "1", "reply_count": "4"})
        if path == "/campaigns/777/statistics":
            rows = self.stats
            if params.get("email_status") == "replied":
                rows = [r for r in rows if r.get("reply_time")]
            off = int(params.get("offset", 0))
            return httpx.Response(200, json={"total_stats": str(len(rows)), "data": rows[off:off + 100]})
        if path == "/leads/":
            lead_id = {"pat@acme.com": 9001, "lee@hooli.com": 9002}.get(params.get("email"))
            return httpx.Response(200, json={"id": lead_id, "email": params.get("email")} if lead_id else {})
        if path.startswith("/campaigns/777/leads/") and path.endswith("/message-history"):
            lead = path.split("/")[4]
            return httpx.Response(200, json={"history": self.history.get(lead, [])})
        if path == "/leads/fetch-categories":
            return httpx.Response(200, json=[{"id": 1, "name": "Interested"}, {"id": 3, "name": "Not Interested"},
                                             {"id": 6, "name": "Out Of Office"}])
        return httpx.Response(200, json={"ok": True})

    def posted(self, path):
        return [b for m, p, _, b in self.calls if m == "POST" and p == path]


@pytest.fixture
def fake():
    return FakeSmartlead()


def make(fake, clock=lambda: NOW):
    api = SmartleadApi(KEY, http=httpx.Client(transport=httpx.MockTransport(fake.handler)), sleep=lambda s: None)
    return Smartlead(KEY, client=api, clock=clock)


def payload():
    seq = make_sequence()
    brief = CampaignBrief(name="c", goal="g", offer_or_lead_magnet="o")
    return build_campaign(name="Acme | c | seq v1", seq=seq, brief=brief,
                          senders=["dana@getnorthwind.com", "sam@getnorthwind.com"], daily_limit=10)


def test_accounts_map_health_warmup_and_limits(fake):
    accts = {a.email: a for a in make(fake).list_accounts()}
    assert accts["dana@getnorthwind.com"].active and accts["dana@getnorthwind.com"].warmup_score == 97
    assert not accts["sam@getnorthwind.com"].active and accts["sam@getnorthwind.com"].warmup_score == 88
    assert accts["dana@getnorthwind.com"].daily_limit == 30 and accts["dana@getnorthwind.com"].raw["id"] == 11


def test_create_campaign_sets_sequences_schedule_settings_and_mailboxes(fake):
    p = payload()
    cid = make(fake).create_campaign(p)
    assert cid == "777"
    assert fake.posted("/campaigns/create") == [{"name": "Acme | c | seq v1"}]
    seqs = fake.posted("/campaigns/777/sequences")[0]["sequences"]
    steps = p["sequences"][0]["steps"]
    assert [s["seq_number"] for s in seqs] == list(range(1, len(steps) + 1))
    # Instantly's delay is after a step; Smartlead's is before it.
    assert seqs[0]["seq_delay_details"]["delay_in_days"] == 0
    assert seqs[1]["seq_delay_details"]["delay_in_days"] == steps[0]["delay"]
    sched = fake.posted("/campaigns/777/schedule")[0]
    s0 = p["campaign_schedule"]["schedules"][0]
    assert sched["start_hour"] == s0["timing"]["from"] and sched["min_time_btw_emails"] == p["email_gap"]
    assert sched["max_new_leads_per_day"] == max(1, p["daily_limit"] // len(steps))
    settings = fake.posted("/campaigns/777/settings")[0]
    assert set(settings["track_settings"]) == {"DONT_TRACK_EMAIL_OPEN", "DONT_TRACK_LINK_CLICK"}
    assert settings["stop_lead_settings"] == "REPLY_TO_AN_EMAIL" and settings["send_as_plain_text"] is True
    assert fake.posted("/campaigns/777/email-accounts") == [{"email_account_ids": [11, 12]}]
    # the key travels as a query parameter on every call
    assert all(params.get("api_key") == KEY for _, _, params, _ in fake.calls)


def test_a_failed_setup_deletes_the_half_made_campaign(fake):
    fake.fail_on = "/schedule"
    with pytest.raises(ProviderError):
        make(fake).create_campaign(payload())
    assert ("DELETE", "/campaigns/777") in [(m, p) for m, p, _, _ in fake.calls]


def test_variables_and_switched_off_versions():
    seqs = [{"steps": [{"delay": 3, "variants": [
        {"subject": "Hi {{firstName}}", "body": "<div>{{companyName}} / {{sendingAccountFirstName}} {{pain}}</div>"},
        {"subject": "Hey", "body": "b", "v_disabled": True},
        {"subject": "Yo", "body": "c"}]}]}]
    row = sequences_body(seqs)["sequences"][0]
    v = row["seq_variants"]
    assert v[0]["subject"] == "Hi {{first_name}}"
    assert v[0]["email_body"] == "<div>{{company_name}} / {{sender_first_name}} {{pain}}</div>"
    assert [x["variant_distribution_percentage"] for x in v] == [50, 0, 50]
    assert [x["variant_label"] for x in v] == ["A", "B", "C"]


def test_schedule_keeps_what_is_not_changed():
    cur = {"timezone": "America/Detroit", "days": [1, 2, 3], "start": "08:00", "end": "16:00", "gap": 9,
           "new_leads": 40}
    assert schedule_body({"daily_limit": 30}, cur, n_steps=3) == {
        "timezone": "America/Detroit", "days_of_the_week": [1, 2, 3], "start_hour": "08:00", "end_hour": "16:00",
        "min_time_btw_emails": 9, "max_new_leads_per_day": 10}
    uk = schedule_body({"campaign_schedule": {"schedules": [{"timezone": "Europe/Isle_of_Man",
                                                             "timing": {"from": "09:00", "to": "17:00"},
                                                             "days": {"1": True, "2": True, "0": False}}]}}, cur)
    assert uk["timezone"] == "Europe/London" and uk["days_of_the_week"] == [1, 2] and uk["max_new_leads_per_day"] == 40


def test_update_campaign_and_daily_limit_read_the_current_schedule(fake):
    s = make(fake)
    s.set_daily_limit("777", 25)
    body = fake.posted("/campaigns/777/schedule")[-1]
    assert body["max_new_leads_per_day"] == 12 and body["timezone"] == "America/Detroit"  # 25 // 2 steps
    out = s.update_campaign("777", GAP_SETTINGS)
    assert out["email_gap"] == GAP_SETTINGS["email_gap"]
    assert fake.posted("/campaigns/777/schedule")[-1]["min_time_btw_emails"] == GAP_SETTINGS["email_gap"]
    with pytest.raises(ProviderError, match="no setting"):
        s.update_campaign("777", UNSUBSCRIBE_HEADER)
    seq = make_sequence()
    out = s.update_campaign("777", {"sequences": build_sequences(seq)})
    assert out["sequences"] and fake.posted("/campaigns/777/sequences")


def test_leads_status_and_stats(fake):
    s = make(fake)
    seq = make_sequence()
    from gtm.leads import Lead
    lead = Lead(key="apollo:k", source="apollo", source_id="k", first_name="Pat", last_name="L", email="pat@acme.com", company_name="Acme",
                company_domain="acme.com", variables={"personal_line": "Hi"})
    totals = s.add_leads("777", [lead_payload(lead, "Dana", "Northwind")] * 150)
    assert totals["upload_count"] == 150 and totals["leads_uploaded"] == 150
    first = fake.posted("/campaigns/777/leads")[0]
    assert len(first["lead_list"]) == 100 and first["settings"]["ignore_global_block_list"] is False
    assert first["lead_list"][0]["custom_fields"]["sender_first_name"] == "Dana"
    s.activate("777")
    s.pause("777")
    assert fake.posted("/campaigns/777/status") == [{"status": "START"}, {"status": "PAUSED"}]
    st = s.campaign_stats("777")
    assert (st.sent, st.bounced, st.unsubscribed, st.replies, st.complaints) == (120, 3, 1, 4, 0)
    assert seq  # sequence helper used above


def test_step_stats_group_by_step_and_version(fake):
    fake.stats = [{"lead_email": "a@x.com", "sequence_number": 1, "seq_variant_id": 501, "sent_time": "t"},
                  {"lead_email": "b@x.com", "sequence_number": 1, "seq_variant_id": 502, "sent_time": "t",
                   "reply_time": "t2"},
                  {"lead_email": "a@x.com", "sequence_number": 2, "seq_variant_id": 601, "sent_time": "t"},
                  {"lead_email": "c@x.com", "sequence_number": 1, "seq_variant_id": 501, "sent_time": None}]
    assert make(fake).step_stats("777") == [{"step": 0, "variant": 0, "sent": 1, "replies": 0},
                                            {"step": 0, "variant": 1, "sent": 1, "replies": 1},
                                            {"step": 1, "variant": 0, "sent": 1, "replies": 0}]


def test_replies_are_listed_and_answered_in_their_thread(fake):
    fake.stats = [{"lead_email": "pat@acme.com", "sequence_number": 1, "sent_time": "t",
                   "reply_time": "2026-12-14T10:00:00Z"},
                  {"lead_email": "nobody@x.com", "sequence_number": 1, "sent_time": "t"}]
    fake.history["9001"] = [
        {"type": "SENT", "from": "dana@getnorthwind.com", "to": "pat@acme.com", "stats_id": "st1",
         "message_id": "<m1@getnorthwind.com>", "time": "2026-12-10T10:00:00Z", "subject": "Hi", "email_body": "x"},
        {"type": "REPLY", "from": "Pat@Acme.com", "to": "dana@getnorthwind.com", "stats_id": "st1",
         "message_id": "<r1@acme.com>", "time": "2026-12-14T10:00:00Z", "subject": "Re: Hi",
         "email_body": "<div>Sounds good, send times</div>"}]
    s = make(fake)
    replies = s.list_replies("777")
    assert len(replies) == 1
    r = replies[0]
    assert r["id"].startswith("sl:777:9001:") and r["from"] == "pat@acme.com" and r["lead_email"] == "pat@acme.com"
    assert r["eaccount"] == "dana@getnorthwind.com" and r["text"] == "Sounds good, send times"
    s.send_reply(reply_to_id=r["id"], eaccount=r["eaccount"], subject=r["subject"], text="Great\n\nTuesday?")
    sent = fake.posted("/campaigns/777/reply-email-thread")[0]
    assert sent["email_stats_id"] == "st1" and sent["reply_message_id"] == "<r1@acme.com>"
    assert sent["email_body"] == "<p>Great</p><br><p>Tuesday?</p>"
    with pytest.raises(ProviderError):
        s.send_reply(reply_to_id="nr-123", eaccount="x", subject="", text="t")


def test_interest_block_stop_and_hold(fake):
    s = make(fake)
    s.set_interest("777", "pat@acme.com", "interested")
    s.set_interest("777", "pat@acme.com", "not_interested")
    s.set_interest("777", "pat@acme.com", "referral")                 # no Smartlead category: nothing
    assert fake.posted("/campaigns/777/leads/9001/category") == [{"category_id": 1, "pause_lead": False},
                                                                 {"category_id": 3, "pause_lead": True}]
    s.block("Spam@Example.com")
    assert fake.posted("/leads/add-domain-block-list") == [{"domain_block_list": ["spam@example.com"]}]
    s.stop_lead("777", "pat@acme.com")
    assert fake.posted("/campaigns/777/leads/9001/pause")
    assert s.pause_lead("777", "lee@hooli.com", NOW + timedelta(days=4, hours=2)) is True
    assert fake.posted("/campaigns/777/leads/9002/resume") == [{"resume_lead_with_delay_days": 5}]
    assert s.pause_lead("777", "ghost@x.com", NOW + timedelta(days=2)) is False
    with pytest.raises(ProviderError):
        s.verify("pat@acme.com")


def test_the_key_never_reaches_errors_or_logs(fake, caplog):
    bad = Smartlead("wrong", client=SmartleadApi(
        "wrong-key-xyz", http=httpx.Client(transport=httpx.MockTransport(fake.handler)), sleep=lambda s: None))
    with pytest.raises(ProviderError) as e:
        bad.list_accounts()
    assert "wrong-key-xyz" not in str(e.value) and "refused" in str(e.value)
    with caplog.at_level(logging.INFO, logger="httpx2"):
        make(fake).list_accounts()
    assert caplog.records and all(KEY not in r.getMessage() for r in caplog.records)


def test_factory_picks_smartlead_per_client(monkeypatch, tmp_path):
    from gtm.config import Settings
    from gtm.providers.factory import build_providers, sender_mode
    from gtm.providers.smartlead import Smartlead as SL
    settings = Settings(data_dir=tmp_path)
    monkeypatch.setenv("GTM_SENDER_ACME", "smartlead")
    monkeypatch.setenv("APOLLO_API_KEY", "a")
    monkeypatch.setenv("INSTANTLY_API_KEY", "i")
    monkeypatch.delenv("SMARTLEAD_API_KEY", raising=False)
    built = build_providers("acme", settings)
    assert sender_mode("acme") == "smartlead" and built.providers.sender is None
    assert "SMARTLEAD_API_KEY" in built.missing
    monkeypatch.setenv("SMARTLEAD_API_KEY_ACME", KEY)
    built = build_providers("acme", settings)
    assert isinstance(built.providers.sender, SL) and built.missing == []
    assert built.providers.verifier is not None                  # Instantly still verifies emails
    monkeypatch.setenv("GTM_SENDER_ACME", "carrier-pigeon")
    assert sender_mode("acme") == "instantly"


def test_guard_job_builds_the_smartlead_sender(monkeypatch):
    from gtm.guard_jobs import _default_sender
    from gtm.providers.smartlead import Smartlead as SL
    monkeypatch.setenv("GTM_SENDER_ACME", "smartlead")
    monkeypatch.delenv("SMARTLEAD_API_KEY", raising=False)
    monkeypatch.delenv("SMARTLEAD_API_KEY_ACME", raising=False)
    with pytest.raises(ValueError, match="SMARTLEAD_API_KEY_ACME"):
        _default_sender("acme")
    monkeypatch.setenv("SMARTLEAD_API_KEY", KEY)
    assert isinstance(_default_sender("acme"), SL)


def test_check_keys_knows_smartlead(monkeypatch):
    from gtm import cli
    monkeypatch.setattr(Smartlead, "check", lambda self: "key accepted; 2 sending mailboxes (1 healthy)")
    assert cli._check_key("SMARTLEAD_API_KEY_ACME", "k").startswith("key accepted")
    assert "SMARTLEAD_API_KEY" in cli.KEY_SERVICES and cli.KEY_SERVICES[:3] == (
        "ANTHROPIC_API_KEY", "APOLLO_API_KEY", "INSTANTLY_API_KEY")
