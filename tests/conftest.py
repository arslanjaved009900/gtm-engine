from __future__ import annotations

import pytest

from gtm.config import Settings
from gtm.schemas import (BusinessBrain, BuyingSignal, CampaignBrief, CampaignICP, Claim, Critique,
                         Differentiator, EmailCritique, EmailStep, Firmographics, GeneralICP,
                         MeetingSetup, ObjectionAnswer, Offer, Outcome, Persona,
                         PersonalizationVariable, ProofPoint, ScoringCriterion, SearchFilters,
                         SenderPersona, Sequence, Variant)


@pytest.fixture
def brain() -> BusinessBrain:
    return BusinessBrain(
        company_name="Northwind Ledger", website="https://northwind.example",
        one_liner="Month-end close automation for multi-entity SaaS finance teams.",
        offer=Offer(what_we_sell="Close automation software", pricing_model="annual subscription",
                    typical_deal_size="$20k-$50k ACV", delivery_model="SaaS"),
        outcomes=[Outcome(outcome="Close the books in 4 days instead of 12", evidence="P1")],
        proof_points=[
            ProofPoint(id="P1", type="case_study", statement="Cut month-end close from 12 to 4 days",
                       customer="Acme Analytics", can_name_customer=True, source="intake 9"),
            ProofPoint(id="P2", type="metric", statement="Saved 60 accountant hours a month",
                       customer="Globex", can_name_customer=False, source="transcript.md"),
        ],
        differentiators=[Differentiator(versus="spreadsheets", difference="Reconciles across entities")],
        competitors=["FloQast"],
        objections=[ObjectionAnswer(objection="We just bought an ERP", approved_answer="We sit on top of it.",
                                    proof_ids=["P1"])],
        forbidden_claims=["guaranteed ROI"],
        tone_of_voice=["direct", "peer-to-peer"],
        sender_persona=SenderPersona(name="Dana Reyes", title="Co-founder", notes="Ex-controller"),
        meeting=MeetingSetup(meeting_type="20-minute intro", duration_minutes=20, booking_link="unknown"),
        open_questions=[], sources=["intake.yaml"],
    )


@pytest.fixture
def general_icp() -> GeneralICP:
    return GeneralICP(
        summary="Multi-entity SaaS, 100-1000 employees.",
        firmographics=Firmographics(industries=["SaaS"], employee_ranges=["201-500"], geographies=["US"],
                                    revenue_ranges=["$20M-$100M"], business_models=["B2B"], technologies=["NetSuite"]),
        buying_committee=[Persona(role="Economic buyer", titles=["CFO"], seniorities=["c_suite"],
                                  pains=["Slow close"], desired_outcomes=["Faster close"], likely_objections=["Timing"])],
        positive_signals=[BuyingSignal(name="Hiring controllers", why_it_matters="Close pain",
                                       data_source="Apollo job postings")],
        disqualifiers=["Single entity"], excluded_domains=[], suggested_campaign_ideas=["CFOs hiring controllers"],
        open_questions=[],
    )


@pytest.fixture
def brief() -> CampaignBrief:
    return CampaignBrief(name="CFOs hiring controllers", goal="15 meetings in 30 days",
                         offer_or_lead_magnet="Close benchmark", cta_type="interest_check")


@pytest.fixture
def campaign_icp() -> CampaignICP:
    return CampaignICP(
        campaign_name="CFOs hiring controllers", segment_definition="Multi-entity SaaS 201-500",
        persona_role="Economic buyer", persona_titles=["CFO", "VP Finance"],
        trigger=BuyingSignal(name="Hiring controllers", why_it_matters="Close pain", data_source="Apollo"),
        angle_hypothesis="Hiring a controller signals close pain.", pains_addressed=["Slow close"],
        proof_ids_to_use=["P1"],
        search_filters=SearchFilters(person_titles=["CFO"], person_seniorities=["c_suite"],
                                     industries_or_keywords=["SaaS"], employee_ranges=["201-500"],
                                     locations=["United States"], technologies=[], job_posting_keywords=["controller"],
                                     exclude_keywords=[]),
        scoring=[ScoringCriterion(criterion="Multi-entity", weight=100, how_to_check="Website")],
        disqualifiers=[], perfect_fit_description="A 300-person SaaS with 3 entities.", risks=[], open_questions=[],
    )


def make_sequence(proof_id: str = "P1") -> Sequence:
    step1 = EmailStep(
        step=1, day_offset=0, purpose="Open", subject="month-end close",
        body=("Hi {{first_name}},\n\n{{personal_line}}\n\nHiring a controller usually means close is "
              "taking too long. Acme Analytics went from 12 days to 4 with us, without adding headcount.\n\n"
              "Worth comparing notes on how they did it?\n\nDana"),
        claims=[Claim(text="12 days to 4", proof_id=proof_id)])
    step2 = EmailStep(step=2, day_offset=3, purpose="Bump with value", subject="",
                      body="{{first_name}}, most teams we see lose two days just reconciling entities. "
                           "Is that true at {{company_name}} too?\n\nDana", claims=[])
    return Sequence(
        campaign_name="CFOs hiring controllers",
        variants=[Variant(variant_id="A", angle="trigger", steps=[step1, step2])],
        personalization_variables=[PersonalizationVariable(
            name="personal_line", description="Observation about their hiring", example="Saw the controller role.",
            fallback="Noticed you're growing the finance team.")],
        notes_for_reviewer="",
    )


def make_critique(seq: Sequence, score: int = 5) -> Critique:
    return Critique(emails=[
        EmailCritique(variant_id=v.variant_id, step=s.step, relevance=score, specificity=score, clarity=score,
                      cta=score, tone=score, issues=[], unsupported_claims=[])
        for v in seq.variants for s in v.steps], summary="ok")


class FakeLLM:
    """Returns queued answers per schema name; records every call."""

    def __init__(self, answers: dict[str, list]):
        self.answers = {k: list(v) for k, v in answers.items()}
        self.calls: list[tuple[str, str]] = []

    def structured(self, *, system, prompt, schema, effort):
        self.calls.append((schema.__name__, prompt))
        return self.answers[schema.__name__].pop(0)

    def research(self, *, system, prompt, effort, task="research"):
        self.calls.append(("research", prompt))
        return "Research notes: northwind.example sells close automation."


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(data_dir=tmp_path / "clients")
