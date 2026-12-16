"""Team chat: routing, instructions, questions, confirmed actions and escalations."""
import json

from conftest import FakeLLM, make_critique, make_sequence
from test_autopilot import SLUG, _live, cfg, client, make_pipe  # noqa: F401 - fixtures
from test_leadpool import _approved, write
from test_phase2 import FakeSender

from gtm.autopilot import Autopilot, CampaignState
from gtm.chat import INBOX, ChatDesk, outbox, pending
from gtm.schemas import CampaignPlan, ChatAnswer, ChatRoute


def say(client, *msgs):
    path = client.dir / INBOX
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        for i, m in enumerate(msgs):
            f.write(json.dumps({"id": m.get("id", f"u{i}"), "at": f"2026-12-16T10:00:0{i}Z", "by": "Sam",
                                "kind": "message", **m}) + "\n")


def route(agent, intent, campaign="", action="none"):
    return ChatRoute(agent=agent, campaign=campaign, intent=intent, action=action, summary="s")


def test_copy_instruction_is_saved_and_applied_on_the_next_step(client, settings, campaign_icp):
    write(client, "agencies", [])
    _approved(client, campaign_icp, "agencies")
    seq = make_sequence()
    llm = FakeLLM({"ChatRoute": [route("copywriter", "instruction", "agencies")],
                   "Sequence": [seq], "Critique": [make_critique(seq)]})
    ap = Autopilot(make_pipe(client, settings, llm), cfg())
    ap._put("agencies", CampaignState(scouted=True))
    say(client, {"text": "@Copywriter email 2 is too long, cut it in half", "to": "copywriter"})
    assert ChatDesk(ap).run() == 1
    assert ap._campaign("agencies").pending_copy.startswith("@Copywriter email 2 is too long")
    reply = outbox(client)[-1]
    assert reply["from"] == "copywriter" and reply["reply_to"] == "u0" and "rewrite the emails" in reply["text"]
    assert pending(client) == []                                   # handled once
    cs = ap._campaign("agencies")
    assert ap._next_step("agencies", cs) is True
    assert client.versions("sequence", "agencies") == [1, 2] and not client.is_approved("sequence", "agencies")
    assert any("From the team: @Copywriter email 2" in p for name, p in llm.calls if name == "Sequence")
    assert cs.pending_copy == ""


def test_strategist_instruction_reaches_planning(client, settings):
    llm = FakeLLM({"ChatRoute": [route("team", "instruction")],
                   "CampaignPlan": [CampaignPlan(campaigns=[], skipped_ideas=[])]})
    ap = Autopilot(make_pipe(client, settings, llm), cfg())
    say(client, {"text": "No fintech for now, try accountancy firms"})
    ChatDesk(ap).run()
    assert ap.state["chat_guidance"] == ["No fintech for now, try accountancy firms"]
    ap.plan()
    plan_prompt = [p for name, p in llm.calls if name == "CampaignPlan"][0]
    assert "From the team chat" in plan_prompt and "try accountancy firms" in plan_prompt


def test_question_is_answered_from_the_data(client, settings, campaign_icp):
    write(client, "agencies", [])
    llm = FakeLLM({"ChatRoute": [route("analyst", "question")],
                   "ChatAnswer": [ChatAnswer(answer="Agencies: 20 uploaded, 1 reply so far.")]})
    ap = Autopilot(make_pipe(client, settings, llm), cfg())
    say(client, {"text": "@Analyst how are agencies doing?", "to": "analyst"})
    ChatDesk(ap).run()
    assert outbox(client)[-1]["from"] == "analyst"
    assert outbox(client)[-1]["text"] == "Agencies: 20 uploaded, 1 reply so far."
    prompt = [p for name, p in llm.calls if name == "ChatAnswer"][0]
    assert '"slug": "agencies"' in prompt or "agencies" in prompt


def test_questions_wait_at_the_spending_limit(client, settings):
    from datetime import datetime, timezone
    llm = FakeLLM({"ChatRoute": [route("analyst", "question")]})
    ap = Autopilot(make_pipe(client, settings, llm), cfg(max_usd_per_day=5))
    ap.state["spend"] = {"days": {datetime.now(timezone.utc).date().isoformat(): 6.0}, "campaigns": {}}
    say(client, {"text": "why so few replies?"})
    ChatDesk(ap).run()
    assert "spending limit is reached" in outbox(client)[-1]["text"]
    assert "ChatAnswer" not in [n for n, _ in llm.calls]


def test_pause_needs_a_confirmation(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    sender = FakeSender()
    llm = FakeLLM({"ChatRoute": [route("operator", "action", SLUG, "pause")]})
    ap = Autopilot(make_pipe(client, settings, llm, sender=sender), cfg())
    say(client, {"id": "u1", "text": "pause the CFO campaign"})
    ChatDesk(ap).run()
    proposal = outbox(client)[-1]
    assert proposal["kind"] == "proposal" and proposal["action"] == {"type": "pause", "campaign": SLUG}
    assert sender.paused == []                                     # nothing happens without a person
    say(client, {"id": "c1", "kind": "confirm", "confirms": proposal["id"], "text": ""})
    say(client, {"id": "c2", "kind": "confirm", "confirms": proposal["id"], "text": ""})
    ChatDesk(ap).run()
    assert sender.paused == ["cmp-1"]                              # once, even if confirmed twice
    assert outbox(client)[-1]["text"].startswith("Done: CFOs is paused")


def test_a_live_campaign_keeps_its_emails(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    llm = FakeLLM({"ChatRoute": [route("copywriter", "instruction", SLUG)]})
    ap = Autopilot(make_pipe(client, settings, llm), cfg())
    say(client, {"text": "make the emails shorter"})
    ChatDesk(ap).run()
    assert "already sending" in outbox(client)[-1]["text"]
    assert ap._campaign(SLUG).pending_copy == ""
    assert ap.state["learnings"][-1].endswith("make the emails shorter")


def test_campaign_work_without_a_campaign_asks_which(client, settings):
    llm = FakeLLM({"ChatRoute": [route("icp", "instruction")]})
    ap = Autopilot(make_pipe(client, settings, llm), cfg())
    say(client, {"text": "target smaller companies"})
    ChatDesk(ap).run()
    assert outbox(client)[-1]["text"].startswith("Which campaign is this for?")


def test_a_stop_is_escalated_once(client, settings, campaign_icp):
    write(client, "slow", [])
    ap = Autopilot(make_pipe(client, settings, FakeLLM({})), cfg())
    cs = ap._campaign("slow")
    ap._stop("slow", cs, "segment check: 1 of 30 sampled people fit (3%); under 10% fit")
    ap._stop("slow", cs, "segment check: 1 of 30 sampled people fit (3%); under 10% fit")
    msgs = [m for m in outbox(client) if m["campaign"] == "slow"]
    assert len(msgs) == 1 and msgs[0]["from"] == "qualifier" and msgs[0]["to"] == "strategist"


def test_chat_runs_first_in_every_autopilot_run(client, settings):
    llm = FakeLLM({"ChatRoute": [route("team", "chat")],
                   "CampaignPlan": [CampaignPlan(campaigns=[], skipped_ideas=[])] * 2})
    say(client, {"text": "hello team"})
    Autopilot(make_pipe(client, settings, llm), cfg()).run()
    assert llm.calls[0][0] == "ChatRoute"
    assert outbox(client)[-1]["text"].startswith("Hi, I'm Nova") and outbox(client)[-1]["thread"] == "team"


def test_nova_hands_team_channel_work_to_the_right_agent(client, settings):
    llm = FakeLLM({"ChatRoute": [route("strategist", "instruction")]})
    ap = Autopilot(make_pipe(client, settings, llm), cfg())
    say(client, {"text": "No fintech for now", "thread": "team"})
    ChatDesk(ap).run()
    nova, agent = outbox(client)[-2:]
    assert nova["from"] == "nova" and nova["to"] == "strategist" and "@Strategist, over to you" in nova["text"]
    assert agent["from"] == "strategist" and agent["thread"] == "team" and agent["reply_to"] == "u0"


def test_nova_answers_team_questions_herself(client, settings):
    llm = FakeLLM({"ChatRoute": [route("analyst", "question")], "ChatAnswer": [ChatAnswer(answer="All quiet.")]})
    ap = Autopilot(make_pipe(client, settings, llm), cfg())
    say(client, {"text": "how are we doing?"})                 # no thread: the team channel
    ChatDesk(ap).run()
    last = outbox(client)[-1]
    assert (last["from"], last["text"], last["thread"]) == ("nova", "All quiet.", "team")
    assert "Nova" in [p for name, p in llm.calls if name == "ChatAnswer"][0]


def test_a_direct_message_goes_to_that_agent_alone(client, settings):
    llm = FakeLLM({"ChatRoute": [route("analyst", "question")], "ChatAnswer": [ChatAnswer(answer="Two live.")]})
    ap = Autopilot(make_pipe(client, settings, llm), cfg())
    say(client, {"text": "how many campaigns are live?", "thread": "dm:copywriter"})
    ChatDesk(ap).run()
    out = outbox(client)
    assert [m["from"] for m in out] == ["copywriter"]            # no Nova in a direct message
    assert out[0]["thread"] == "dm:copywriter" and out[0]["text"] == "Two live."
