import json
from datetime import datetime, timedelta, timezone

from conftest import FakeLLM
from test_autopilot import SLUG, ReplySender, _live, cfg, client, make_pipe, reply  # noqa: F401 (fixture)

from gtm.autopilot import Autopilot
from gtm.crm import Pipeline as Deals
from gtm.followups import FollowUps, parse_referral
from gtm.leads import LeadStore
from gtm.schemas import FollowUpDraft, ReplyDecision, ReplyDecisions

UTC = timezone.utc
T0 = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)


def decision(**kw) -> ReplyDecision:
    return ReplyDecision(**{"reply_id": "r1", "category": "not_now", "summary": "try me in a month",
                            "answer": "Of course, I will check back then.\n\nDana", "needs_human": False,
                            "follow_up_days": 30, "referred_contact": "", "offered_slot_ids": [],
                            "book_slot_id": "", "unanswered_question": "", **kw})


def test_parse_referral():
    assert parse_referral("Sarah Lee <sarah@acme.com>") == ("sarah@acme.com", "Sarah", "Lee")
    assert parse_referral("sarah.lee@acme.com") == ("sarah.lee@acme.com", "Sarah", "Lee")
    assert parse_referral("Sarah in finance")[0] == ""                   # no email: a person follows up


def test_not_now_schedules_a_check_in_that_is_sent_when_due(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    sender = ReplySender(replies=[reply(1, "Not now, maybe in a month")])
    llm = FakeLLM({"ReplyDecisions": [ReplyDecisions(decisions=[decision()])],
                   "FollowUpDraft": [FollowUpDraft(answer="Hi Pat, you said a month ago that now might suit. "
                                                          "Is it a better time?\n\nDana", needs_human=False)]})
    clock = {"t": T0}
    ap = Autopilot(make_pipe(client, settings, llm, sender=sender), cfg(reply_mode="send"),
                   wallclock=lambda: clock["t"])
    ap.replies()
    ap.follow_ups()                                                   # not due yet
    assert [s["reply_to_id"] for s in sender.sent] == ["r1"]
    deal = Deals(client.dir).deals["pat@acme.com"]
    assert deal["stage"] == "nurture" and deal["next_action"] == "check in as they asked"

    clock["t"] = T0 + timedelta(days=31)
    ap2 = Autopilot(make_pipe(client, settings, llm, sender=sender), cfg(reply_mode="send"),
                    wallclock=lambda: clock["t"])
    ap2.follow_ups()
    assert [s["reply_to_id"] for s in sender.sent] == ["r1", "r1"]   # threaded on their reply
    assert FollowUps(client.dir).items[0]["status"] == "answered"
    ap2.follow_ups()                                                  # done once only
    assert len(sender.sent) == 2


def test_follow_up_is_a_draft_in_draft_mode(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    FollowUps(client.dir, clock=lambda: T0).schedule(email="pat@acme.com", campaign=SLUG, days=0,
                                                     kind="no_show", reason="missed the call",
                                                     reply={"id": "r9", "eaccount": "dana@getnorthwind.com",
                                                            "subject": "s"})
    sender = ReplySender()
    llm = FakeLLM({"FollowUpDraft": [FollowUpDraft(answer="Sorry we missed each other.", needs_human=False)]})
    Autopilot(make_pipe(client, settings, llm, sender=sender), cfg(reply_mode="draft"),
              wallclock=lambda: T0).follow_ups()
    assert sender.sent == []
    rows = [json.loads(x) for x in (client.dir / "campaigns" / SLUG / "replies.jsonl").read_text().splitlines()]
    assert rows[-1]["status"] == "draft" and rows[-1]["category"] == "follow_up_no_show"


def test_a_new_answer_cancels_the_scheduled_check_in(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    fu = FollowUps(client.dir, clock=lambda: T0)
    fu.schedule(email="pat@acme.com", campaign=SLUG, days=10, kind="not_now", reason="later")
    sender = ReplySender(replies=[reply(1, "Actually, let's talk now")])
    llm = FakeLLM({"ReplyDecisions": [ReplyDecisions(decisions=[decision(category="interested", follow_up_days=0)])]})
    Autopilot(make_pipe(client, settings, llm, sender=sender), cfg(reply_mode="draft"),
              wallclock=lambda: T0).replies()
    assert FollowUps(client.dir).items[0]["status"] == "cancelled"
    assert Deals(client.dir).deals["pat@acme.com"]["stage"] == "interested"


def test_a_referral_with_an_email_becomes_a_lead(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    sender = ReplySender(replies=[reply(1, "Not me, talk to Sarah Lee <sarah@acme.com>")])
    llm = FakeLLM({"ReplyDecisions": [ReplyDecisions(decisions=[decision(
        category="referral", follow_up_days=0, referred_contact="Sarah Lee <sarah@acme.com>")])]})
    Autopilot(make_pipe(client, settings, llm, sender=sender), cfg(reply_mode="draft"),
              wallclock=lambda: T0).replies()
    leads = {lead.email: lead for lead in LeadStore(client.dir / "campaigns" / SLUG).load()}
    new = leads["sarah@acme.com"]
    assert new.status == "verified" and new.first_name == "Sarah" and new.company_domain == "acme.com"


def test_a_suppressed_referral_is_not_added(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    (client.dir / "suppression.txt").write_text("acme.com\n")
    sender = ReplySender(replies=[reply(1, "Talk to sarah@acme.com")])
    llm = FakeLLM({"ReplyDecisions": [ReplyDecisions(decisions=[decision(
        category="referral", follow_up_days=0, referred_contact="sarah@acme.com")])]})
    Autopilot(make_pipe(client, settings, llm, sender=sender), cfg(reply_mode="draft"),
              wallclock=lambda: T0).replies()
    assert "sarah@acme.com" not in {lead.email for lead in LeadStore(client.dir / "campaigns" / SLUG).load()}


def test_pipeline_moves_forward_only_and_summarises(tmp_path):
    d = Deals(tmp_path, clock=lambda: T0)
    d.on_reply("a@x.com", "interested", "yes")
    d.on_reply("a@x.com", "question", "how much")                     # does not move back
    assert d.deals["a@x.com"]["stage"] == "interested"
    d.on_reply("b@x.com", "unsubscribe", "stop")
    assert d.deals["b@x.com"]["stage"] == "lost"
    s = json.loads((tmp_path / "crm" / "summary.json").read_text())
    assert s["by_stage"]["interested"] == 1 and s["by_stage"]["lost"] == 1


def test_an_undeliverable_referral_is_not_added(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    sender = ReplySender(replies=[reply(1, "Talk to sam@acme.com")])
    llm = FakeLLM({"ReplyDecisions": [ReplyDecisions(decisions=[decision(
        category="referral", follow_up_days=0, referred_contact="sam@acme.com")])]})
    pipe = make_pipe(client, settings, llm, sender=sender)
    pipe.providers.verifier.results["sam@acme.com"] = "invalid"
    Autopilot(pipe, cfg(reply_mode="draft"), wallclock=lambda: T0).replies()
    assert "sam@acme.com" not in {lead.email for lead in LeadStore(client.dir / "campaigns" / SLUG).load()}
