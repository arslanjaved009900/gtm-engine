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
    assert rec["settings_version"] == 1 and rec["organization"] == "org-1" and rec["status"] == "active"
    assert "campaign_schedule" in sender.patched[0][1] and sender.patched[1][1] == {"insert_unsubscribe_header": True}
    assert rec["unsubscribe_header"] is True
    ap._apply_settings(SLUG, rec)
    assert len(sender.patched) == 2                     # applied once per settings version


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
    assert rec["settings_version"] == 1 and rec["unsubscribe_header"] is False
    assert "did not take the unsubscribe header" in ap.report.actions[0]


def test_planned_briefs_carry_the_sender_company(client, settings):
    from gtm.schemas import CampaignPlan
    from test_autopilot import planned
    llm = FakeLLM({"CampaignPlan": [CampaignPlan(campaigns=[planned()], skipped_ideas=[])]})
    Autopilot(make_pipe(client, settings, llm), cfg(sender_company="Northwind")).plan()
    assert json.loads((client.dir / "campaigns" / SLUG / "brief.yaml").read_text())["sender_company"] == "Northwind"
