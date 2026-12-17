import json
from datetime import datetime, timedelta, timezone

from gtm.booking import MeetingBook, Slot
from gtm.crm import Pipeline as Deals
from gtm.followups import FollowUps
from gtm.knowledge import Knowledge
from gtm.report import results, to_markdown, write

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)


def _reply(campaign_dir, **row):
    campaign_dir.mkdir(parents=True, exist_ok=True)
    with (campaign_dir / "replies.jsonl").open("a") as f:
        f.write(json.dumps({"at": (NOW - timedelta(days=1)).isoformat(), "status": "answered",
                            "needs_human": False, **row}) + "\n")


def test_results_count_meetings_replies_and_waiting_work(tmp_path):
    a, b = tmp_path / "campaigns" / "cfos", tmp_path / "campaigns" / "controllers"
    _reply(a, category="interested")
    _reply(a, category="question", status="draft", needs_human=True)
    _reply(a, category="out_of_office")                              # not a person: not counted
    _reply(a, category="interested", at=(NOW - timedelta(days=30)).isoformat())   # too old
    _reply(b, category="unsubscribe", status="skipped")
    _reply(b, category="follow_up_not_now")                          # our own follow-up: not a reply

    book = MeetingBook(tmp_path)
    start = NOW + timedelta(days=2)
    book.add("pat@acme.com", Slot(start, start + timedelta(minutes=30)), {"link": "https://meet"},
             campaign="cfos", title="Intro")
    past = book.add("lee@b.com", Slot(NOW - timedelta(days=1), NOW - timedelta(days=1, minutes=-30)), {},
                    campaign="cfos", title="Intro")
    past.update(status="no-show", outcome_at=NOW.isoformat())
    book.save()

    deals = Deals(tmp_path)
    deals.move("pat@acme.com", "meeting_booked", "booked")
    deals.move("x@y.com", "replied", "replied")
    FollowUps(tmp_path, clock=lambda: NOW).schedule(email="z@y.com", campaign="cfos", days=3,
                                                    kind="not_now", reason="next week")
    Knowledge(tmp_path).log_unanswered("Do you support Xero?", "pat@acme.com", "cfos")

    r = results(tmp_path, at=NOW)
    assert (r["meetings_booked"], r["no_shows"], r["replies"], r["positive_replies"]) == (2, 1, 3, 2)
    assert r["drafts_waiting"] == 1 and r["unsubscribes"] == 1 and r["answered_by_agent"] == 1
    assert r["campaigns"]["cfos"] == {"replies": 2, "positive": 2, "unsubscribes": 0, "answered_by_agent": 1,
                                      "drafts_waiting": 1, "meetings_booked": 2}
    assert [m["email"] for m in r["upcoming_meetings"]] == ["pat@acme.com"]
    assert r["pipeline"] == {"replied": 1, "meeting_booked": 1}
    assert r["follow_ups_next_7d"] == 1 and r["open_questions"][0].startswith("Do you support Xero?")

    md = to_markdown(r, "America/New_York")
    assert "**2 meetings booked** from 3 replies" in md and "| cfos | 2 | 2 | 2 | 1 |" in md
    assert "Fri 18 Dec, 07:00" in md and "Xero" in md


def test_empty_client_still_reports(tmp_path):
    path = write(tmp_path, at=NOW)
    assert "**0 meetings booked** from 0 replies" in path.read_text()
    assert json.loads(path.with_suffix(".json").read_text())["reply_to_meeting"] == 0.0


def test_every_unsent_draft_is_waiting(tmp_path):
    _reply(tmp_path / "campaigns" / "cfos", category="interested", status="draft", needs_human=False)
    assert results(tmp_path, at=NOW)["drafts_waiting"] == 1
