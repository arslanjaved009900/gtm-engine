import json

from conftest import FakeLLM
from test_autopilot import SLUG, _live, cfg, client, make_pipe  # noqa: F401 - fixtures
from test_phase2 import FakeSender

from gtm.autopilot import Autopilot
from gtm.operator import LaunchRecord, schedule_for, sender_first_name, sending_settings
from gtm.schemas import CampaignBrief


def brief(regions, **kw):
    return CampaignBrief(name="x", goal="g", offer_or_lead_magnet="o", regions=regions, **kw)


def test_schedule_suits_the_regions_unless_one_was_chosen():
    assert schedule_for(brief(["United States"])) == ("America/Detroit", "09:00", "17:00")
    assert schedule_for(brief(["United Kingdom"])) == ("Europe/Isle_of_Man", "09:00", "17:00")
    assert schedule_for(brief(["United States", "United Kingdom"])) == ("America/Detroit", "09:00", "12:00")
    chosen = brief(["United States", "United Kingdom"], sending_window="10:00-15:00")
    assert schedule_for(chosen) == ("America/Detroit", "10:00", "15:00")


def test_sending_settings_carry_the_regional_schedule():
    s = sending_settings(brief(["United Kingdom"]))
    assert s["campaign_schedule"]["schedules"][0]["timezone"] == "Europe/Isle_of_Man"
    assert "insert_unsubscribe_header" not in s          # never in the create call


def test_placeholder_sender_names_are_left_blank(brain):
    brain.sender_persona.name = "unknown"
    assert sender_first_name(brain) == ""
    brain.sender_persona.name = "Dana Reyes"
    assert sender_first_name(brain) == "Dana"


class SettingsSender(FakeSender):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.patched = []

    def update_campaign(self, campaign_id, fields):
        self.patched.append((campaign_id, fields))
        return {"id": campaign_id, "organization": "org-1"}

    def campaign_stats(self, campaign_id):
        from gtm.providers.base import CampaignStats
        return CampaignStats(sent=0, bounced=0, complaints=0, unsubscribed=0, replies=0, raw={})


def test_live_campaigns_get_the_settings_once_and_record_their_workspace(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    sender = SettingsSender()
    ap = Autopilot(make_pipe(client, settings, FakeLLM({}), sender=sender), cfg())
    ap._apply_settings(SLUG, LaunchRecord(client.dir / "campaigns" / SLUG).load())
    rec = LaunchRecord(client.dir / "campaigns" / SLUG).load()
    assert rec["settings_version"] == 2 and rec["organization"] == "org-1" and rec["status"] == "active"
    sent = [fields for _, fields in sender.patched]
    assert {"email_gap": 9, "random_wait_max": 6} in sent                # 9-15 minutes between emails
    assert {"insert_unsubscribe_header": True} in sent
    assert any("campaign_schedule" in f for f in sent)                   # no lead locations: regional hours
    assert rec["unsubscribe_header"] is True and rec["gap"] is True
    n = len(sender.patched)
    ap._apply_settings(SLUG, rec)
    assert len(sender.patched) == n                     # nothing changed: nothing sent to Instantly again


def test_a_rejected_unsubscribe_header_keeps_the_new_hours(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)

    class Picky(SettingsSender):
        def update_campaign(self, campaign_id, fields):
            if "insert_unsubscribe_header" in fields:
                raise RuntimeError("400 unknown field")
            return super().update_campaign(campaign_id, fields)
    ap = Autopilot(make_pipe(client, settings, FakeLLM({}), sender=Picky()), cfg())
    ap._apply_settings(SLUG, LaunchRecord(client.dir / "campaigns" / SLUG).load())
    rec = LaunchRecord(client.dir / "campaigns" / SLUG).load()
    assert rec["settings_version"] == 2 and rec["unsubscribe_header"] is False and rec["gap"] is True
    assert "did not take the unsubscribe header" in ap.report.actions[-1]


def test_a_rejected_random_gap_keeps_everything_else(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)

    class NoRandom(SettingsSender):
        def update_campaign(self, campaign_id, fields):
            if "random_wait_max" in fields:
                raise RuntimeError("400 unknown field")
            return super().update_campaign(campaign_id, fields)
    ap = Autopilot(make_pipe(client, settings, FakeLLM({}), sender=NoRandom()), cfg())
    ap._apply_settings(SLUG, LaunchRecord(client.dir / "campaigns" / SLUG).load())
    rec = LaunchRecord(client.dir / "campaigns" / SLUG).load()
    assert rec["gap"] is False and rec["unsubscribe_header"] is True
    assert "emails stay 9 minutes apart" in ap.report.actions[-1]


def _locate(client, locations):
    from test_autopilot import person

    from gtm.leads import LeadStore
    folder = client.dir / "campaigns" / SLUG
    leads = []
    for i, loc in enumerate(locations):
        lead = person(100 + i, f"co{i}.com")
        lead.email, lead.status, lead.verification, lead.location = f"p{i}@co{i}.com", "uploaded", "verified", loc
        leads.append(lead)
    LeadStore(folder).save(leads)


def test_live_campaign_is_retimed_to_where_its_leads_are_and_its_inboxes_real_limits(client, settings, campaign_icp):
    from gtm.providers.base import SenderAccount
    _live(client, settings, campaign_icp)
    _locate(client, ["London, England, United Kingdom"] * 6 + ["New York, New York, United States"] * 3)
    sender = SettingsSender(accounts=[SenderAccount("dana@getnorthwind.com", True, 98, 15)])
    rec = LaunchRecord(client.dir / "campaigns" / SLUG).load()
    rec["senders"] = ["dana@getnorthwind.com"]
    LaunchRecord(client.dir / "campaigns" / SLUG).save(rec)
    ap = Autopilot(make_pipe(client, settings, FakeLLM({}), sender=sender), cfg())
    ap._apply_settings(SLUG, rec)
    patch = next(f for _, f in sender.patched if "campaign_schedule" in f)
    window = patch["campaign_schedule"]["schedules"][0]
    assert window["timezone"] == "Europe/Isle_of_Man" and (window["timing"]["from"], window["timing"]["to"]) == ("14:00", "17:00")
    assert patch["daily_limit"] == 15                   # the inbox's real limit, not 25 or 30
    assert any("6 UK, 3 US Eastern" in a and "15 emails a day from 1 inboxes" in a for a in ap.report.actions)


def test_shared_inboxes_are_split_between_live_campaigns(client, settings, campaign_icp):
    from gtm.providers.base import SenderAccount
    _live(client, settings, campaign_icp)
    other = client.dir / "campaigns" / "other-campaign"
    other.mkdir(parents=True)
    LaunchRecord(other).save({"campaign_id": "cmp-2", "status": "active", "senders": ["dana@getnorthwind.com"]})
    pipe = make_pipe(client, settings, FakeLLM({}), sender=SettingsSender())
    _, cap = pipe.sending_plan(SLUG, pipe._brief(SLUG), ["dana@getnorthwind.com"],
                               [SenderAccount("dana@getnorthwind.com", True, 98, 15)], 25, [])
    assert cap.per_inbox == {"dana@getnorthwind.com": 7} and "shared with 1 other campaign" in cap.summary()


def test_a_guardian_slowdown_halves_real_sending_and_the_plan_keeps_it(client, settings, campaign_icp):
    from gtm.providers.base import CampaignStats, SenderAccount
    _live(client, settings, campaign_icp)
    folder = client.dir / "campaigns" / SLUG
    LaunchRecord(folder).save({**LaunchRecord(folder).load(), "senders": ["dana@getnorthwind.com"],
                               "daily_limit": 25, "daily_total": 15})

    class Bouncy(SettingsSender):
        def campaign_stats(self, campaign_id):
            return CampaignStats(sent=100, bounced=2, complaints=0, unsubscribed=0, replies=0, raw={})
    sender = Bouncy(accounts=[SenderAccount("dana@getnorthwind.com", True, 98, 15)])
    pipe = make_pipe(client, settings, FakeLLM({}), sender=sender)
    assert pipe.guard(SLUG).action == "throttle"
    assert sender.limits == [7]                          # half of the 15 it really sent, not half of 25
    rec, _ = pipe.refresh_sending(SLUG, LaunchRecord(folder).load(), sender.list_accounts())
    assert rec["daily_total"] == 7 and all(f.get("daily_limit", 7) == 7 for _, f in sender.patched)


def test_planned_briefs_carry_the_sender_company(client, settings):
    from test_autopilot import planned

    from gtm.schemas import CampaignPlan
    llm = FakeLLM({"CampaignPlan": [CampaignPlan(campaigns=[planned()], skipped_ideas=[])]})
    Autopilot(make_pipe(client, settings, llm), cfg(sender_company="Northwind")).plan()
    assert json.loads((client.dir / "campaigns" / SLUG / "brief.yaml").read_text())["sender_company"] == "Northwind"
