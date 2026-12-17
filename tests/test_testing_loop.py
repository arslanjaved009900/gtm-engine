"""Capacity, lead runway, test checkpoints, champion/challenger and fewer, bigger campaigns."""

from datetime import UTC, datetime, timezone

from conftest import FakeLLM, make_critique, make_sequence
from test_autopilot import (  # noqa: F401 - fixtures
    SLUG,
    _live,
    cfg,
    client,
    make_pipe,
    planned,
)
from test_phase2 import FakeSender

from gtm.autopilot import Autopilot, CampaignState
from gtm.capacity import add_business_days, checkpoint_due, runway, variant_stats
from gtm.operator import LaunchRecord, build_sequences
from gtm.providers.base import CampaignStats, SenderAccount
from gtm.schemas import (
    CampaignPlan,
    CampaignVerdict,
    Challenger,
    PerformanceReport,
    Review,
    Sequence,
    Variant,
)


# --------------------------------------------------------------------------- pure rules
def test_runway_keeps_a_week_ready_and_never_builds_past_two():
    r = runway(per_day=100, qualified=50, researched=100, waiting=200, runway_days=7, max_runway_days=14)
    assert (r.ready, r.target, r.need) == (350, 700, 350)           # tops up to a week, not more
    assert runway(per_day=100, qualified=0, researched=300, waiting=500, runway_days=7,
                  max_runway_days=14).need == 0                      # 8 days ready: nothing to add


def test_variant_stats_count_people_from_the_first_step():
    rows = [{"step": 0, "variant": 0, "sent": 260, "replies": 3}, {"step": 1, "variant": 0, "sent": 200, "replies": 2},
            {"step": 0, "variant": 1, "sent": 240, "replies": 1}]
    assert variant_stats(rows, 2) == [{"contacted": 260, "sent": 460, "replies": 5},
                                      {"contacted": 240, "sent": 240, "replies": 1}]


def test_a_checkpoint_waits_for_the_whole_sequence_and_late_replies():
    reached = "2026-12-01T10:00:00+00:00"                            # a Tuesday
    due, when = checkpoint_due(reached, 12, 3, now=datetime(2026, 12, 15, tzinfo=UTC))
    assert not due and when == add_business_days(datetime(2026, 12, 13, 10, tzinfo=UTC), 3)
    assert checkpoint_due(reached, 12, 3, now=datetime(2026, 12, 17, 11, tzinfo=UTC))[0]


def test_switched_off_versions_stay_in_place_in_instantly():
    seq = make_sequence()
    b = seq.variants[0].model_copy(update={"variant_id": "B", "retired": True})
    c = seq.variants[0].model_copy(update={"variant_id": "C"})
    steps = build_sequences(seq.model_copy(update={"variants": [seq.variants[0], b, c]}))[0]["steps"]
    assert [v.get("v_disabled", False) for v in steps[0]["variants"]] == [False, True, False]


# --------------------------------------------------------------------------- the loop
def two_versions(client):
    seq = make_sequence()
    b = Variant(variant_id="B", angle="cost", steps=[s.model_copy() for s in seq.variants[0].steps],
                retired=False, tests="")
    seq = seq.model_copy(update={"variants": [seq.variants[0], b]})
    client.save("sequence", seq, campaign=SLUG)
    client.approve("sequence", by="lead", campaign=SLUG)
    rec = LaunchRecord(client.dir / "campaigns" / SLUG).load()
    LaunchRecord(client.dir / "campaigns" / SLUG).save({**rec, "sequence_version": 2, "senders": ["dana@getnorthwind.com"]})
    return seq


class LoopSender(FakeSender):
    def __init__(self, per_version=(260, 255), replies=(6, 1), **kw):
        super().__init__(accounts=[SenderAccount("dana@getnorthwind.com", True, 98, 15)], **kw)
        self.rows = [{"step": 0, "variant": i, "sent": n, "replies": r} for i, (n, r) in enumerate(zip(per_version, replies))]
        self.patched = []
        self.stats = CampaignStats(sent=sum(per_version), bounced=0, complaints=0, unsubscribed=0,
                                   replies=sum(replies), raw={"leads_count": 600, "contacted_count": sum(per_version)})

    def step_stats(self, campaign_id):
        return self.rows

    def update_campaign(self, campaign_id, fields):
        self.patched.append(fields)
        if "sequences" in fields:
            return {"sequences": fields["sequences"]}
        return {"id": campaign_id}


def _ap(client, settings, llm, sender, **kw):
    return Autopilot(make_pipe(client, settings, llm, sender=sender), cfg(**kw))


def test_no_verdict_and_no_model_call_before_every_version_reaches_the_sample(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    two_versions(client)
    llm = FakeLLM({})
    ap = _ap(client, settings, llm, LoopSender(per_version=(260, 120)))
    ap.analyze()
    assert llm.calls == [] and not ap._campaign(SLUG).sample_at


def test_sample_reached_starts_the_clock_and_the_analyst_waits(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    two_versions(client)
    llm = FakeLLM({})
    ap = _ap(client, settings, llm, LoopSender())
    ap.analyze()
    cs = ap._campaign(SLUG)
    assert llm.calls == [] and cs.sample_at and cs.stage.startswith("testing: judged on")


def _due(ap):
    cs = ap._campaign(SLUG)
    cs.sample_at = "2026-01-01T00:00:00+00:00"
    ap._put(SLUG, cs)


def verdict(**kw):
    return PerformanceReport(summary="A beats B", learnings=["SDR-cost angle wins"], next_campaign_ideas=[],
                             verdicts=[CampaignVerdict(**{"campaign": SLUG, "decision": "iterate_copy",
                                                          "reason": "A 2.3% vs B 0.4% replies",
                                                          "winning_variant": "A", "champion": "A",
                                                          "retire_variants": ["B"],
                                                          "next_test": "subject line: name the cost", **kw})])


def test_a_due_checkpoint_names_the_champion_and_queues_one_challenger(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    two_versions(client)
    llm = FakeLLM({"PerformanceReport": [verdict()]})
    ap = _ap(client, settings, llm, LoopSender())
    _due(ap)
    ap.analyze()
    cs = ap._campaign(SLUG)
    assert [n for n, _ in llm.calls] == ["PerformanceReport"]
    assert cs.champion == "A" and cs.test_round == 2 and cs.last_verdict_at
    assert cs.challenger["retire"] == ["B"] and cs.challenger["next_test"].startswith("subject line")


def test_the_challenger_is_checked_approved_and_sent_to_instantly_with_the_loser_switched_off(client, settings,
                                                                                            campaign_icp):
    _live(client, settings, campaign_icp)
    seq = two_versions(client)
    new = Variant(variant_id="Z", angle="cost subject", retired=False, tests="",
                  steps=[s.model_copy(update={"day_offset": 9}) for s in seq.variants[0].steps])
    challenger = Challenger(variant=new, change="subject names the cost", hypothesis="cost is the pain")
    llm = FakeLLM({"PerformanceReport": [verdict()], "Challenger": [challenger],
                   "Critique": [make_critique(Sequence(campaign_name="x", personalization_variables=[], notes_for_reviewer="",
                                                       variants=[new.model_copy(update={"variant_id": "C"})]))],
                   "Review": [Review(approve=True, blocking_reasons=[], notes=[], confidence=5)]})
    sender = LoopSender()
    ap = _ap(client, settings, llm, sender)
    _due(ap)
    ap.analyze()
    ap.challengers()
    seq = client.load("sequence", Sequence, campaign=SLUG)
    assert [(v.variant_id, v.retired) for v in seq.variants] == [("A", False), ("B", True), ("C", False)]
    assert [s.day_offset for s in seq.variants[2].steps] == [0, 3]          # the champion's timing, not the draft's
    pushed = next(f for f in sender.patched if "sequences" in f)["sequences"][0]["steps"][0]["variants"]
    assert [v.get("v_disabled", False) for v in pushed] == [False, True, False]
    assert LaunchRecord(client.dir / "campaigns" / SLUG).load()["sequence_version"] == 3
    assert ap._campaign(SLUG).challenger == {}
    assert any("test round 2 started with challenger C" in a for a in ap.report.actions)


def test_a_challenger_with_new_placeholders_is_refused(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    seq = two_versions(client)
    steps = [seq.variants[0].steps[0].model_copy(update={"body": "Hi {{first_name}}, {{funding_round}} ..."}),
             seq.variants[0].steps[1]]
    bad = Variant(variant_id="Z", angle="x", steps=steps, retired=False, tests="")
    critique = make_critique(Sequence(campaign_name="x", variants=[bad.model_copy(update={"variant_id": "C"})],
                                      personalization_variables=[], notes_for_reviewer=""))
    llm = FakeLLM({"Challenger": [Challenger(variant=bad, change="x", hypothesis="y")] * 3,
                   "Critique": [critique] * 3})
    ap = _ap(client, settings, llm, LoopSender())
    cs = ap._campaign(SLUG)
    cs.champion, cs.challenger = "A", {"champion": "A", "retire": ["B"], "next_test": "opening line"}
    ap._put(SLUG, cs)
    ap.challengers()
    seq = client.load("sequence", Sequence, campaign=SLUG)
    assert [(v.variant_id, v.retired) for v in seq.variants] == [("A", False), ("B", True)]   # loser still off
    assert any("didn't pass the Copy Critic" in a and "funding_round" in a for a in ap.report.actions)


def test_three_rounds_under_the_bar_stop_the_campaign_and_free_its_place(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    two_versions(client)
    llm = FakeLLM({"PerformanceReport": [verdict(decision="iterate_copy")]})
    ap = _ap(client, settings, llm, LoopSender(replies=(1, 0)))
    cs = ap._campaign(SLUG)
    cs.test_round = 3
    ap._put(SLUG, cs)
    _due(ap)
    ap.analyze()
    cs = ap._campaign(SLUG)
    assert cs.list_done and "3 test round(s)" in cs.stop_reason and ap.active() == []


def test_no_second_campaign_before_the_first_has_a_test_verdict(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    llm = FakeLLM({"CampaignPlan": [CampaignPlan(campaigns=[planned("SaaS founders")], skipped_ideas=[])]})
    ap = _ap(client, settings, llm, LoopSender(), max_active_campaigns=2)
    ap._put(SLUG, CampaignState(stage="live"))
    ap.plan()
    assert llm.calls == []                                                # still unproven: no plan, no cost
    cs = ap._campaign(SLUG)
    cs.last_verdict_at = "2026-12-01T00:00:00+00:00"
    ap._put(SLUG, cs)
    ap.plan()
    assert [n for n, _ in llm.calls] == ["CampaignPlan"]
    capacity = llm.calls[0][1].split("<sending_capacity>")[1].split("</sending_capacity>")[0]
    assert "emails_per_day: 15" in capacity and "new_people_per_day: 4" in capacity


def test_new_campaigns_wait_out_the_cooldown(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    llm = FakeLLM({"CampaignPlan": [CampaignPlan(campaigns=[planned("SaaS founders")], skipped_ideas=[])]})
    ap = _ap(client, settings, llm, LoopSender(), max_active_campaigns=2)
    ap._put(SLUG, CampaignState(stage="live", last_verdict_at="2026-12-01T00:00:00+00:00"))
    ap.state["last_planned_at"] = datetime.now(UTC).isoformat()
    ap.plan()
    assert llm.calls == []
