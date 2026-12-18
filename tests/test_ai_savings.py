"""The cheaper ways of working: per-lead copy on Sonnet, research only 2 days ahead, sorting tasks without
extended thinking, and out-of-office auto-replies handled by rules."""

import json
from datetime import date

from gtm.agents.replies import plain_out_of_office
from gtm.autopilot import AutopilotSettings, research_room
from gtm.capacity import runway
from gtm.config import Settings
from gtm.schemas import ChatRoute
from tests.test_llm import make_llm, message

TODAY = date(2026, 12, 18)


# ---- 1. per-lead emails and LinkedIn messages on Sonnet ------------------------------------------------------
def test_per_lead_copy_runs_on_sonnet_at_medium_effort():
    s = Settings()
    for task in ("PersonalEmail", "PersonalMessage"):
        assert s.models[task] == "claude-sonnet-5-5"
        assert s.model_efforts[task] == "medium"
    # The campaign template and the strategy stay on the default model.
    assert "Sequence" not in s.models and "CampaignPlan" not in s.models


# ---- 2. research only what the next 2 days send -------------------------------------------------------------
def test_research_covers_two_days_of_sending_while_lists_keep_a_week():
    cfg = AutopilotSettings()
    assert cfg.research_runway_days == 2 and cfg.runway_days == 7
    rw = runway(per_day=50, qualified=400, researched=0, waiting=0, runway_days=7, max_runway_days=14)
    assert research_room(rw, upload_ready=0, cfg=cfg) == 100          # 2 days x 50 a day, not 7 x 50
    assert research_room(rw, upload_ready=80, cfg=cfg) == 20
    assert research_room(rw, upload_ready=150, cfg=cfg) == 0           # already 3 days researched
    assert research_room(None, upload_ready=0, cfg=cfg) == cfg.research_accounts_per_run


def test_research_never_goes_past_the_lead_runway():
    cfg = AutopilotSettings(research_runway_days=10, runway_days=3)
    rw = runway(per_day=10, qualified=100, researched=0, waiting=0, runway_days=3, max_runway_days=14)
    assert research_room(rw, upload_ready=0, cfg=cfg) == 30


# ---- 5. sorting tasks without extended thinking --------------------------------------------------------------
def _route(text="team"):
    return {"agent": text, "intent": "question", "campaign": "", "summary": ""}


def test_sorting_tasks_run_lean():
    llm, sent = make_llm([message([{"type": "text", "text": json.dumps(_route())}])])
    try:
        llm.structured(system="S", prompt="p", schema=ChatRoute, effort="low")
    except Exception:   # the schema may want other fields; only the request matters here
        pass
    body = sent[0][1]
    assert body["model"] == "claude-haiku-5-5"
    assert body["thinking"] == {"type": "disabled"}
    assert body["max_tokens"] == Settings().lean_tasks["ChatRoute"]


def test_writing_tasks_keep_thinking():
    from gtm.schemas import Outcome
    llm, sent = make_llm([message([{"type": "text", "text": json.dumps({"outcome": "x", "evidence": "P1"})}])])
    llm.structured(system="S", prompt="p", schema=Outcome, effort="high")
    assert sent[0][1]["thinking"] == {"type": "adaptive"}
    assert sent[0][1]["max_tokens"] == Settings().max_tokens


def test_a_lean_task_that_runs_out_is_retried_with_full_settings():
    from gtm.schemas import Assessments
    llm, sent = make_llm([
        message([{"type": "text", "text": "{\"assess"}], stop_reason="max_tokens"),
        message([{"type": "text", "text": json.dumps({"assessments": []})}]),
    ])
    llm.structured(system="S", prompt="p", schema=Assessments, effort="low")
    first, second = sent[0][1], sent[1][1]
    assert first["thinking"] == {"type": "disabled"} and first["max_tokens"] == 8000
    assert second["model"] == Settings().model
    assert second["thinking"] == {"type": "adaptive"} and second["max_tokens"] == Settings().max_tokens


# ---- 6. out-of-office auto-replies by rules ----------------------------------------------------------------
def reply(subject="Automatic reply: Quick question", text="I am out of the office until January 5th with limited "
          "access to email. For urgent matters contact Sam at sam@acme.com.", **kw):
    return {"id": "r1", "from": "ana@acme.com", "subject": subject, "text": text, **kw}


def test_a_plain_out_of_office_is_handled_without_the_ai():
    d = plain_out_of_office(reply(), TODAY)
    assert d is not None
    assert d.category == "out_of_office" and d.answer == "" and not d.needs_human
    assert d.return_date == "2027-01-05"


def test_the_return_date_our_sender_read_is_used():
    d = plain_out_of_office(reply(auto_reply=True, subject="Re: hi", return_date="2027-01-09"), TODAY)
    assert d is not None and d.return_date == "2027-01-09"


def test_an_out_of_office_without_a_date_still_skips_the_ai():
    d = plain_out_of_office(reply(text="I'm on vacation and will reply when I'm back."), TODAY)
    assert d is not None and d.return_date == ""


def test_anything_more_than_away_still_goes_to_the_ai():
    left = "I am out of the office. Note: I am no longer with Acme; please contact jo@acme.com instead."
    assert plain_out_of_office(reply(text=left), TODAY) is None                       # a change of contact
    asks = "Out of office until Monday. What does this cost?"
    assert plain_out_of_office(reply(text=asks), TODAY) is None                       # a real question
    assert plain_out_of_office(reply(subject="Re: Quick question"), TODAY) is None   # not marked automatic
    ticket = "Thanks for contacting support. Your ticket number is 4411."
    assert plain_out_of_office(reply(text=ticket), TODAY) is None                     # automatic, but not "away"


def test_a_refused_lean_request_retries_on_the_same_cheap_model():
    import anthropic
    import httpx2 as httpx
    from gtm.llm import ClaudeLLM
    from gtm.schemas import Assessments
    sent = []

    def handler(request):
        body = json.loads(request.content)
        sent.append(body)
        if body["thinking"] == {"type": "disabled"}:
            return httpx.Response(400, json={"type": "error", "error": {"type": "invalid_request_error",
                                                                         "message": "not supported"}})
        return httpx.Response(200, json=message([{"type": "text", "text": json.dumps({"assessments": []})}]))

    client = anthropic.Anthropic(api_key="test", base_url="https://api.test", max_retries=0,
                                 http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    ClaudeLLM(Settings(), client=client).structured(system="S", prompt="p", schema=Assessments, effort="low")
    assert [b["model"] for b in sent] == ["claude-haiku-5-5", "claude-haiku-5-5"]       # never Opus
    assert sent[1]["thinking"] == {"type": "adaptive"}
