"""Company knowledge (knowledge/company.json and company.md, written by the app) in the Copywriter's,
the Personalizer's and the Reply Handler's prompts."""

import json

from conftest import FakeLLM, make_critique, make_sequence
from test_autopilot import ReplySender, _live, cfg, make_pipe, reply
from test_phase2 import person
from test_phase2 import pipeline as phase2_pipeline
from test_phase2 import store  # noqa: F401 (a fixture)

from gtm.agents.researcher import personalize
from gtm.autopilot import Autopilot
from gtm.knowledge import company_knowledge
from gtm.leads import LeadStore
from gtm.schemas import LinkedInCopy, LeadVariables, Personalization, ReplyDecision, ReplyDecisions
from gtm.store import ClientStore

C = "cfos-hiring-controllers"

COMPANY = {
    "company": {"name": "Northwind Ledger", "website": "https://northwind.example", "industry": "Fintech",
                "size": "11-50", "linkedin": "https://www.linkedin.com/company/northwind"},
    "products": [
        {"name": "Close Autopilot", "value_proposition": "Close the books in 4 days, not 12.",
         "pain_points": ["Reconciling 6 entities by hand", "Late board packs", "Audit scramble", "Overtime",
                         "a fifth one"],
         "features": ["Intercompany matching", "NetSuite sync"]},
        {"name": "Spend Guard", "value_proposition": "", "pain_points": [], "features": []},   # nothing to say
        "not a product",
    ],
    "customers": [
        {"name": "Acme Analytics", "industry": "SaaS", "result": "Cut month-end close from 12 to 4 days",
         "quote": "We got our weekends back."},
        {"name": "No Result Inc", "industry": "SaaS", "result": ""},
        {"name": "Globex", "result": "Saved 60 accountant hours a month"},
        {"name": "Initech", "result": "Board pack two days earlier"},
        {"name": "Hooli", "result": "A fourth result is left out"},
    ],
    "icp": "Finance leaders at multi-entity SaaS companies, 100-1000 people.",
}


def write_company(client_dir, data=COMPANY, md=None):
    folder = client_dir / "knowledge"
    folder.mkdir(parents=True, exist_ok=True)
    if data is not None:
        (folder / "company.json").write_text(data if isinstance(data, str) else json.dumps(data))
    if md is not None:
        (folder / "company.md").write_text(md)


def test_company_knowledge_is_compact(tmp_path):
    write_company(tmp_path)
    k = company_knowledge(tmp_path)
    assert k["company"] == {"name": "Northwind Ledger", "website": "https://northwind.example",
                            "industry": "Fintech", "size": "11-50"}
    assert [p["name"] for p in k["products"]] == ["Close Autopilot"]            # empty products left out
    assert len(k["products"][0]["pain_points"]) == 4
    assert [c["name"] for c in k["customer_results"]] == ["Acme Analytics", "Globex", "Initech"]
    assert "quote" not in json.dumps(k) and k["ideal_customer"].startswith("Finance leaders")


def test_company_knowledge_absent_or_malformed(tmp_path):
    assert company_knowledge(tmp_path) is None
    write_company(tmp_path, data="{not json")
    assert company_knowledge(tmp_path) is None
    write_company(tmp_path, data="{not json", md="# Northwind\n\nWe close books fast.")
    assert company_knowledge(tmp_path) == "# Northwind\n\nWe close books fast."      # the Markdown instead
    write_company(tmp_path, data={"products": "oops", "customers": [None, 3, {"result": 5}], "icp": {"x": []}})
    assert company_knowledge(tmp_path) == {"customer_results": [{"result": "5"}]}   # what is usable, no crash
    write_company(tmp_path, data=[1, 2], md="")
    assert company_knowledge(tmp_path) is None


def test_the_copywriter_gets_the_company_knowledge_next_to_the_business_profile(store, settings):  # noqa: F811
    seq = make_sequence()
    copy = LinkedInCopy(invite_note="", message_1="Hi {{first_name}}", message_2="Still worth a look?",
                        extra_messages=[], claims=[], notes_for_reviewer="")
    llm = FakeLLM({"Sequence": [seq, seq], "Critique": [make_critique(seq), make_critique(seq)],
                   "LinkedInCopy": [copy]})
    pipe = phase2_pipeline(store, settings, llm=llm)
    pipe.write_copy(C)
    assert "company_knowledge" not in llm.calls[0][1]                  # none yet: the prompt is as before
    write_company(store.dir)
    pipe.write_copy(C)
    prompt = [p for n, p in llm.calls if n == "Sequence"][1]
    assert prompt.index("<business_brain>") < prompt.index("<company_knowledge>") < prompt.index("<campaign_icp>")
    assert "Reconciling 6 entities by hand" in prompt and "Close the books in 4 days" in prompt
    assert "Cut month-end close from 12 to 4 days" in prompt and "We got our weekends back" not in prompt
    pipe.write_linkedin_copy(C)
    assert "Close Autopilot" in [p for n, p in llm.calls if n == "LinkedInCopy"][0]


def test_the_personalizer_gets_it(settings, campaign_icp, tmp_path):
    write_company(tmp_path)
    llm = FakeLLM({"Personalization": [Personalization(leads=[LeadVariables(lead_key="apollo:1", values=[],
                                                                           exclude_reason="")])]})
    personalize(llm, settings, [person(1, "acme.com")], "notes", make_sequence().personalization_variables,
                campaign_icp, company=company_knowledge(tmp_path))
    assert "Intercompany matching" in llm.calls[0][1]


def test_the_reply_handler_gets_it(settings, brain, general_icp, campaign_icp):
    s = ClientStore(settings.data_dir, "northwind")
    for doc, model in (("brain", brain), ("general_icp", general_icp)):
        s.save(doc, model)
        s.approve(doc, by="lead")
    _live(s, settings, campaign_icp)
    write_company(s.dir)
    sender = ReplySender(replies=[reply(1, "What does it do exactly?")])
    llm = FakeLLM({"ReplyDecisions": [ReplyDecisions(decisions=[ReplyDecision(
        reply_id="r1", category="question", summary="asks", answer="It matches intercompany entries.",
        needs_human=False, follow_up_days=0, referred_contact="", offered_slot_ids=[], book_slot_id="",
        unanswered_question="")])]})
    Autopilot(make_pipe(s, settings, llm, sender=sender), cfg()).replies()
    prompt = [p for n, p in llm.calls if n == "ReplyDecisions"][0]
    assert "<company_knowledge>" in prompt and "Saved 60 accountant hours a month" in prompt
    assert LeadStore(s.dir / "campaigns" / C).load()
