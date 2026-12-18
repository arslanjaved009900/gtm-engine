"""The Intake Analyst reads Company knowledge, and takes notes for the business profile from the team chat."""
import pytest
import yaml
from conftest import FakeLLM
from test_autopilot import cfg, make_pipe
from test_chat import route, say

from gtm import pipeline as pipeline_mod
from gtm.autopilot import Autopilot
from gtm.chat import CHAT_NOTES, ChatDesk, outbox, pending
from gtm.pipeline import MAX_KNOWLEDGE_CHARS, Pipeline
from gtm.store import ClientStore


@pytest.fixture
def store(settings) -> ClientStore:
    """A client whose business profile is written but not approved, and no ideal customer yet."""
    s = ClientStore(settings.data_dir, "northwind")
    s.dir.mkdir(parents=True, exist_ok=True)
    (s.dir / "intake.yaml").write_text(yaml.safe_dump({"company": {"name": "Northwind Ledger"}}))  # no website
    return s


# --------------------------------------------------------------------------- Company knowledge in the intake
def _capture(monkeypatch, brain):
    seen = {}

    def fake_build_brain(llm, settings, intake, documents, notes):
        seen["documents"] = documents
        return brain
    monkeypatch.setattr(pipeline_mod, "build_brain", fake_build_brain)
    return seen


def test_intake_reads_company_knowledge_and_website_summary(store, settings, brain, monkeypatch):
    seen = _capture(monkeypatch, brain)
    (store.dir / "inputs").mkdir()
    (store.dir / "inputs" / "call.md").write_text("Call notes")
    (store.dir / "knowledge").mkdir()
    (store.dir / "knowledge" / "company.md").write_text("# Company\n\nWe sell close automation.")
    (store.dir / "knowledge" / "website-summary.md").write_text("x" * (MAX_KNOWLEDGE_CHARS + 500))
    assert Pipeline(store, FakeLLM({}), settings).intake(research=False) == 1
    docs = dict(seen["documents"])
    assert list(docs) == ["call.md", "company_knowledge.md", "website_summary.md"]
    assert docs["company_knowledge.md"] == "# Company\n\nWe sell close automation."
    assert len(docs["website_summary.md"]) == MAX_KNOWLEDGE_CHARS          # capped


def test_intake_skips_missing_or_empty_knowledge(store, settings, brain, monkeypatch):
    seen = _capture(monkeypatch, brain)
    (store.dir / "knowledge").mkdir()
    (store.dir / "knowledge" / "company.md").write_text("  \n\n ")          # empty: skipped
    Pipeline(store, FakeLLM({}), settings).intake(research=False)
    assert seen["documents"] == []


def test_company_knowledge_reaches_the_intake_prompt(store, settings, brain):
    (store.dir / "knowledge").mkdir()
    (store.dir / "knowledge" / "website-summary.md").write_text("Northwind automates month-end close.")
    llm = FakeLLM({"BusinessBrain": [brain]})
    Pipeline(store, llm, settings).intake(research=False)
    prompt = [p for name, p in llm.calls if name == "BusinessBrain"][0]
    assert 'document name="website_summary.md"' in prompt and "automates month-end close" in prompt


# --------------------------------------------------------------------------- @Intake Analyst in the chat
@pytest.mark.parametrize("enabled", [False, True])
def test_intake_message_is_handled_before_approval_on_or_off(store, settings, brain, enabled):
    store.save("brain", brain)                          # v1, waiting for a person
    llm = FakeLLM({"BusinessBrain": [brain]})
    say(store, {"id": "u1", "text": "@Intake Analyst we also sell to hospitals", "to": "intake"})
    r = Autopilot(make_pipe(store, settings, llm), cfg(enabled=enabled)).run()

    assert store.versions("brain") == [1, 2] and not store.is_approved("brain")   # approval stays manual
    notes = (store.dir / CHAT_NOTES).read_text()
    assert "we also sell to hospitals" in notes and "Sam" in notes and "2026-12-16T10:00:00Z" in notes
    assert not (store.dir / "inputs" / "notes.md").exists()                     # the app's file is not touched
    prompt = [p for name, p in llm.calls if name == "BusinessBrain"][0]
    assert 'document name="chat-notes.md"' in prompt and "we also sell to hospitals" in prompt
    reply = outbox(store)[-1]
    assert reply["from"] == "intake" and reply["reply_to"] == "u1"
    assert reply["text"] == ("I've written version 2 of your business profile with your note. Review and approve "
                             "it in Knowledge base → Business profile.")
    assert (store.dir / "brain" / "v2.md").exists()                              # readable copy, as the job writes
    assert pending(store) == []
    assert "approve the business profile" in r.note()
    assert [n for n, _ in llm.calls] == ["BusinessBrain"]                       # nothing routed, nothing else run


def test_several_intake_messages_make_one_new_version(store, settings, brain):
    llm = FakeLLM({"BusinessBrain": [brain]})
    say(store, {"id": "u1", "text": "Our price starts at $20k", "to": "intake"},
        {"id": "u2", "text": "We have a SOC 2 report", "thread": "dm:intake"},
        {"id": "u3", "text": "Main competitor is FloQast", "thread": "dm:intake"})
    Autopilot(make_pipe(store, settings, llm), cfg(enabled=False)).run()
    assert [n for n, _ in llm.calls] == ["BusinessBrain"] and store.versions("brain") == [1]
    notes = (store.dir / CHAT_NOTES).read_text()
    assert all(t in notes for t in ("$20k", "SOC 2", "FloQast"))
    replies = [m for m in outbox(store) if m["from"] == "intake"]
    assert {(m["thread"], m["reply_to"]) for m in replies} == {("team", "u1"), ("dm:intake", "u3")}
    assert all("version 1" in m["text"] and "your notes" in m["text"] for m in replies)
    assert pending(store) == []


def test_other_agents_still_wait_for_approval(store, settings, brain):
    store.save("brain", brain)
    llm = FakeLLM({"BusinessBrain": [brain]})
    say(store, {"id": "u1", "text": "@Copywriter shorter emails please", "to": "copywriter"},
        {"id": "u2", "text": "we sell to hospitals too", "to": "intake"})
    Autopilot(make_pipe(store, settings, llm), cfg()).run()
    assert [n for n, _ in llm.calls] == ["BusinessBrain"]                       # the copywriter's is not routed
    assert [m["id"] for m in pending(store)] == ["u1"]


def test_a_failed_rewrite_apologises_and_retries_next_run(store, settings, brain):
    llm = FakeLLM({"BusinessBrain": []})                # the Intake Analyst fails this run
    say(store, {"id": "u1", "text": "we sell to hospitals too", "to": "intake"})
    r = Autopilot(make_pipe(store, settings, llm), cfg(enabled=False)).run()
    assert [m["id"] for m in pending(store)] == ["u1"] and store.versions("brain") == []
    assert outbox(store)[-1]["from"] == "intake" and outbox(store)[-1]["text"].startswith("Sorry")
    assert any(e.startswith("intake_chat:") for e in r.errors)

    llm.answers["BusinessBrain"] = [brain]
    Autopilot(make_pipe(store, settings, llm), cfg(enabled=False)).run()
    assert store.versions("brain") == [1] and pending(store) == []
    assert (store.dir / CHAT_NOTES).read_text().count("we sell to hospitals too") == 1   # noted once
    assert outbox(store)[-1]["text"].startswith("I've written version 1")


def test_no_ai_budget_keeps_the_message(store, settings, brain):
    llm = FakeLLM({"BusinessBrain": [brain]})
    say(store, {"id": "u1", "text": "we sell to hospitals too", "to": "intake"})
    Autopilot(make_pipe(store, settings, llm), cfg(enabled=False), credit_usd_left=0).run()
    assert llm.calls == [] and store.versions("brain") == []
    assert [m["id"] for m in pending(store)] == ["u1"]
    assert "can't write the business profile right now" in outbox(store)[-1]["text"]
    assert "we sell to hospitals too" in (store.dir / CHAT_NOTES).read_text()


def test_out_of_ai_credit_skips_the_rewrite(store, settings, brain):
    llm = FakeLLM({"BusinessBrain": [brain]})
    ap = Autopilot(make_pipe(store, settings, llm), cfg(enabled=False))
    ap.no_ai = "out of credit"
    say(store, {"id": "u1", "text": "we sell to hospitals too", "to": "intake"})
    ap.intake_chat()
    assert llm.calls == [] and [m["id"] for m in pending(store)] == ["u1"]
    assert "rewriting the business profile from the team chat" in ap.ai_waiting[""]


def test_team_channel_message_routed_to_intake(store, settings, brain, general_icp):
    for doc, model in (("brain", brain), ("general_icp", general_icp)):
        store.save(doc, model)
        store.approve(doc, by="lead")
    llm = FakeLLM({"ChatRoute": [route("intake", "instruction")], "BusinessBrain": [brain]})
    ap = Autopilot(make_pipe(store, settings, llm), cfg())
    say(store, {"id": "u1", "text": "our main offer is now the close benchmark"})   # no @mention
    assert ChatDesk(ap).run() == 1
    assert store.versions("brain") == [1, 2] and not store.is_approved("brain")
    assert outbox(store)[-1]["from"] == "intake" and outbox(store)[-1]["thread"] == "team"
    assert pending(store) == []


# --------------------------------------------------------------------------- @ICP Strategist before the ideal customer
ICP_WAIT = ("I'll write the ideal customer as soon as the business profile is approved. Approve it in "
            "Knowledge base → Business profile.")


def test_icp_waits_for_the_business_profile(store, settings, brain):
    store.save("brain", brain)                          # not approved
    llm = FakeLLM({})
    say(store, {"id": "u1", "text": "@ICP Strategist focus on hospitals", "to": "icp"})
    for enabled in (False, True):                       # two runs: one reply only
        Autopilot(make_pipe(store, settings, llm), cfg(enabled=enabled)).run()
    assert llm.calls == [] and store.versions("general_icp") == []
    assert [m["id"] for m in pending(store)] == ["u1"]
    assert [m["text"] for m in outbox(store) if m["from"] == "icp"] == [ICP_WAIT]
    assert not (store.dir / CHAT_NOTES).exists()


@pytest.mark.parametrize("enabled", [False, True])
def test_icp_message_writes_the_ideal_customer_before_approval(store, settings, brain, general_icp, enabled):
    store.save("brain", brain)
    store.approve("brain", by="lead")
    llm = FakeLLM({"GeneralICP": [general_icp]})
    say(store, {"id": "u1", "text": "Focus on hospitals with 500+ beds", "to": "icp"},
        {"id": "u2", "text": "Skip the public sector", "to": "icp"})
    r = Autopilot(make_pipe(store, settings, llm), cfg(enabled=enabled)).run()
    assert [n for n, _ in llm.calls] == ["GeneralICP"]                          # once for both notes
    assert store.versions("general_icp") == [1] and not store.is_approved("general_icp")
    assert (store.dir / "general_icp" / "v1.md").exists()
    prompt = llm.calls[0][1]
    assert "<team_notes>" in prompt and "500+ beds" in prompt and "Skip the public sector" in prompt
    reply = outbox(store)[-1]
    assert (reply["from"], reply["reply_to"]) == ("icp", "u2")
    assert reply["text"] == ("I've written version 1 of your ideal customer. Review and approve it in Knowledge "
                             "base → Business profile.")
    assert pending(store) == [] and "approve the business profile" in r.note()


def test_icp_messages_go_the_usual_way_once_the_ideal_customer_is_approved(store, settings, brain, general_icp):
    for doc, model in (("brain", brain), ("general_icp", general_icp)):
        store.save(doc, model)
        store.approve(doc, by="lead")
    say(store, {"id": "u1", "text": "target smaller companies", "to": "icp"})
    assert pending(store, early=True) == [] and [m["id"] for m in pending(store, early=False)] == ["u1"]
    llm = FakeLLM({"ChatRoute": [route("icp", "instruction")]})
    ap = Autopilot(make_pipe(store, settings, llm), cfg())
    ap.icp_chat()
    assert llm.calls == []                                                     # not the early path
    ChatDesk(ap).run()
    assert [n for n, _ in llm.calls] == ["ChatRoute"] and store.versions("general_icp") == [1]
    assert outbox(store)[-1]["text"].startswith("Which campaign is this for?")


def test_icp_note_waits_for_budget_and_ai_credit(store, settings, brain, general_icp):
    store.save("brain", brain)
    store.approve("brain", by="lead")
    llm = FakeLLM({"GeneralICP": [general_icp]})
    say(store, {"id": "u1", "text": "Focus on hospitals", "thread": "dm:icp"})
    Autopilot(make_pipe(store, settings, llm), cfg(enabled=False), credit_usd_left=0).run()
    assert llm.calls == [] and [m["id"] for m in pending(store)] == ["u1"]
    assert "can't write the ideal customer right now" in outbox(store)[-1]["text"]
    ap = Autopilot(make_pipe(store, settings, llm), cfg(enabled=False))
    ap.no_ai = "out of credit"
    ap.icp_chat()
    assert llm.calls == [] and [m["id"] for m in pending(store)] == ["u1"]
    assert "writing the ideal customer from the team chat" in ap.ai_waiting[""]
    assert (store.dir / CHAT_NOTES).read_text().count("Focus on hospitals") == 1
