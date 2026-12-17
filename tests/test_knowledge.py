import json

from conftest import FakeLLM
from test_autopilot import SLUG, ReplySender, _live, cfg, client, make_pipe, reply  # noqa: F401 (fixture)

from gtm.autopilot import Autopilot
from gtm.knowledge import Knowledge, chunks
from gtm.schemas import ReplyDecision, ReplyDecisions

FAQ = """# Security

We are SOC 2 Type II audited every year. Data is stored in AWS us-east-1 and encrypted at rest.

# Pricing

Plans start at $1,200 per month for up to 5 entities. Annual contracts get two months free.

# Integrations

Works with NetSuite, Sage Intacct and QuickBooks Online. Setup takes about two weeks.
"""


def kb_with(dir_, text=FAQ, name="faq.md"):
    (dir_ / "knowledge").mkdir(parents=True, exist_ok=True)
    (dir_ / "knowledge" / name).write_text(text)
    return Knowledge(dir_)


def test_chunks_keep_their_heading_and_size():
    parts = chunks(FAQ)
    assert [p.split("\n")[0] for p in parts] == ["Security", "Pricing", "Integrations"]
    long = "# Big\n\n" + "\n\n".join("word " * 60 for _ in range(10))
    assert all(len(p) <= 1400 for p in chunks(long)) and all(p.startswith("Big") for p in chunks(long))


def test_search_finds_the_right_passage(tmp_path):
    kb = kb_with(tmp_path)
    assert kb.search("Do you integrate with NetSuite?")[0]["text"].startswith("Integrations")
    assert kb.search("are you soc 2 compliant")[0]["text"].startswith("Security")
    assert kb.search("how much does it cost per month")[0]["text"].startswith("Pricing")
    assert kb.search("hello thanks") == []                     # only stop words
    assert not Knowledge(tmp_path / "nothing") and Knowledge(tmp_path / "nothing").search("x") == []


def test_unanswered_questions_are_logged_once_and_not_searched(tmp_path):
    kb = kb_with(tmp_path)
    assert kb.log_unanswered("Do you support Xero?", "pat@acme.com", "cfos")
    assert not kb.log_unanswered("do you support  xero?", "lee@b.com", "cfos")
    text = (tmp_path / "knowledge" / "unanswered.md").read_text()
    assert text.count("Xero") == 1 and "pat@acme.com" in text
    assert all(p["source"] != "unanswered.md" for p in Knowledge(tmp_path).passages)


def test_replies_get_knowledge_and_gaps_are_logged(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    kb_with(client.dir)
    sender = ReplySender(replies=[reply(1, "Interesting. Do you work with NetSuite and do you support Xero?")])

    class Check(FakeLLM):
        def structured(self, *, system, prompt, schema, effort):
            self.calls.append((schema.__name__, prompt))
            assert "Sage Intacct" in prompt, "the integrations passage should be in the prompt"
            return ReplyDecisions(decisions=[ReplyDecision(
                reply_id="r1", category="question", summary="asks about NetSuite and Xero",
                answer="Yes to NetSuite; let me check on Xero.\n\nDana", needs_human=True, follow_up_days=0,
                referred_contact="", offered_slot_ids=[], book_slot_id="",
                unanswered_question="Do you support Xero?")])

    ap = Autopilot(make_pipe(client, settings, Check({}), sender=sender), cfg(reply_mode="send"))
    ap.replies()
    row = json.loads((client.dir / "campaigns" / SLUG / "replies.jsonl").read_text().splitlines()[0])
    assert row["unanswered_question"] == "Do you support Xero?" and row["status"] == "draft"
    assert "Xero" in (client.dir / "knowledge" / "unanswered.md").read_text()
    assert any("unanswered.md" in w for w in ap.report.waiting)


def test_no_knowledge_folder_changes_nothing(client, settings, campaign_icp):
    _live(client, settings, campaign_icp)
    sender = ReplySender(replies=[reply(1, "Do you work with NetSuite?")])

    class Check(FakeLLM):
        def structured(self, *, system, prompt, schema, effort):
            assert "knowledge:" not in prompt
            return ReplyDecisions(decisions=[])

    Autopilot(make_pipe(client, settings, Check({}), sender=sender), cfg(reply_mode="send")).replies()


def test_a_huge_hash_line_is_text_not_a_heading_and_chunking_ends(tmp_path):
    text = "#1 priority " + "x " * 700 + "\n" + "more words " * 300
    parts = chunks(text)
    assert parts and all(len(p) <= 1400 for p in parts)
    long_heading = "# " + "h" * 1000 + "\n\n" + "body " * 400
    assert all(len(p) <= 1400 for p in chunks(long_heading))
