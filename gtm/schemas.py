"""Typed documents that flow between the Phase 1 agents.

Every model here is used as a structured-output schema, so keep fields to
plain types (str, int, bool, lists, nested models, Literal enums). Anything
an agent cannot verify goes into `open_questions` instead of being invented.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator

# ---------------------------------------------------------------------------
# Business brain (client level, stable)
# ---------------------------------------------------------------------------



def _fill_missing(**defaults):
    """A before-validator that fills fields older saved documents lack. The fields stay required in the
    JSON schema the models see (strict outputs require every field), but old files still load."""
    @model_validator(mode="before")
    @classmethod
    def fill(cls, data):
        return {**defaults, **data} if isinstance(data, dict) else data
    return fill


class Offer(BaseModel):
    what_we_sell: str
    pricing_model: str = Field(description="How the client charges, or 'unknown'.")
    typical_deal_size: str = Field(description="Range or 'unknown'.")
    delivery_model: str = Field(description="e.g. SaaS, done-for-you service, hybrid.")


class Outcome(BaseModel):
    outcome: str = Field(description="A result customers buy, in the buyer's words.")
    evidence: str = Field(description="Metric or proof backing it, or 'none yet'.")


class ProofPoint(BaseModel):
    id: str = Field(description="Stable id like P1, P2. Copy cites these ids.")
    type: Literal["case_study", "metric", "logo", "testimonial", "award", "other"]
    statement: str = Field(description="The exact claim copy is allowed to make.")
    customer: str = Field(description="Customer name, or 'anonymous' if not public.")
    can_name_customer: bool
    source: str = Field(description="Where this came from: intake answer, URL, transcript.")


class Differentiator(BaseModel):
    versus: str = Field(description="A named competitor or 'status quo'.")
    difference: str


class ObjectionAnswer(BaseModel):
    objection: str
    approved_answer: str
    proof_ids: list[str]


class SenderPersona(BaseModel):
    name: str
    title: str
    notes: str = Field(description="Background that makes the sender credible.")


class MeetingSetup(BaseModel):
    meeting_type: str = Field(description="e.g. 20-min intro call, audit walkthrough.")
    duration_minutes: int
    booking_link: str = Field(description="Calendar link or 'unknown'.")


class BusinessBrain(BaseModel):
    company_name: str
    website: str
    one_liner: str = Field(description="What they do for whom, in one plain sentence.")
    offer: Offer
    outcomes: list[Outcome]
    proof_points: list[ProofPoint]
    differentiators: list[Differentiator]
    competitors: list[str]
    objections: list[ObjectionAnswer]
    forbidden_claims: list[str] = Field(
        description="Things copy must never say (legal, unverified, client preference)."
    )
    tone_of_voice: list[str]
    sender_persona: SenderPersona
    meeting: MeetingSetup
    open_questions: list[str] = Field(
        description="Gaps that need the client's answer. Never fill these by guessing."
    )
    sources: list[str]


# ---------------------------------------------------------------------------
# General ICP (client level, stable)
# ---------------------------------------------------------------------------


class Firmographics(BaseModel):
    industries: list[str]
    employee_ranges: list[str] = Field(description="e.g. '51-200'.")
    geographies: list[str]
    revenue_ranges: list[str]
    business_models: list[str]
    technologies: list[str] = Field(description="Tech-stack signals that indicate fit.")


class Persona(BaseModel):
    role: str = Field(description="e.g. Economic buyer, Champion, User.")
    titles: list[str]
    seniorities: list[str]
    pains: list[str]
    desired_outcomes: list[str]
    likely_objections: list[str]


class BuyingSignal(BaseModel):
    name: str = Field(description="e.g. 'Hiring SDRs', 'Raised Series A'.")
    why_it_matters: str
    data_source: str = Field(description="Where we can detect it: Apollo job postings, news, etc.")


class GeneralICP(BaseModel):
    summary: str
    firmographics: Firmographics
    buying_committee: list[Persona]
    positive_signals: list[BuyingSignal]
    disqualifiers: list[str]
    excluded_domains: list[str] = Field(description="Existing customers, partners, competitors.")
    suggested_campaign_ideas: list[str] = Field(
        description="Segment x persona x trigger combinations worth a campaign."
    )
    open_questions: list[str]


# ---------------------------------------------------------------------------
# Campaign brief (written by a person) and campaign ICP (agent)
# ---------------------------------------------------------------------------


class CampaignBrief(BaseModel):
    name: str
    goal: str = Field(description="e.g. 'Book 15 qualified intro calls in 30 days'.")
    offer_or_lead_magnet: str
    cta_type: Literal["meeting", "interest_check", "resource", "referral"] = "interest_check"
    segment_hint: str = ""
    target_contacts_per_month: int = 1000
    regions: list[str] = Field(default_factory=lambda: ["United States"])
    success_metric: str = "Held meetings per 1,000 contacted"
    data_credit_budget: str = ""
    notes: str = ""
    # Phase 2: list building and launch. Defaults are deliberately conservative.
    max_enrichment_credits: int = Field(500, description="Hard cap on data credits for this campaign.")
    min_fit_score: int = Field(60, description="Qualifier score (0-100) a lead needs to be emailed.")
    allow_catch_all: bool = Field(False, description="Send to catch-all addresses (higher bounce risk).")
    max_contacts_per_company: int = 2
    sender_emails: list[str] = Field(default_factory=list, description="Instantly inboxes to send from.")
    sending_timezone: str = "America/Detroit"   # Instantly's name for US Eastern
    sending_window: str = Field("09:00-17:00", description="Working hours, in the leads' own local time when "
                                                           "timing_by_lead_location is on.")
    timing_by_lead_location: bool = Field(True, description="Pick the sending window from where the leads are; "
                                                            "off: send in sending_timezone.")
    sending_days: list[int] = Field(default_factory=lambda: [1, 2, 3, 4, 5], description="0=Sunday.")
    daily_limit_per_inbox: int = Field(30, description="Requested; the Guardian can only lower it.")
    sender_company: str = Field("", description="Company name the emails sign with; empty: the profile's name.")


class SearchFilters(BaseModel):
    person_titles: list[str]
    person_seniorities: list[str]
    industries_or_keywords: list[str]
    employee_ranges: list[str]
    locations: list[str]
    technologies: list[str]
    job_posting_keywords: list[str] = Field(description="For hiring signals; empty if unused.")
    exclude_keywords: list[str]


class ScoringCriterion(BaseModel):
    criterion: str
    weight: int = Field(description="Points out of 100; weights sum to 100.")
    how_to_check: str


class CampaignICP(BaseModel):
    campaign_name: str
    segment_definition: str
    persona_role: str
    persona_titles: list[str]
    trigger: BuyingSignal
    angle_hypothesis: str = Field(description="Why this persona, with this trigger, cares now.")
    pains_addressed: list[str]
    proof_ids_to_use: list[str]
    search_filters: SearchFilters
    scoring: list[ScoringCriterion]
    disqualifiers: list[str]
    perfect_fit_description: str = Field(
        description="What a perfect-fit lead looks like, so a person can hand-pick 20 examples."
    )
    risks: list[str]
    open_questions: list[str]


# ---------------------------------------------------------------------------
# Sequence (Copywriter) and critique (Copy Critic)
# ---------------------------------------------------------------------------


class Claim(BaseModel):
    text: str = Field(description="The factual claim as it appears in the email.")
    proof_id: str = Field(description="Business-brain proof id backing it.")


class EmailStep(BaseModel):
    step: int
    day_offset: int = Field(description="Days after the previous step; 0 for step 1.")
    purpose: str
    subject: str = Field(description="Empty string means reply in the same thread.")
    body: str = Field(description="Plain text. Use {{variable}} placeholders only.")
    claims: list[Claim]


class Variant(BaseModel):
    variant_id: str = Field(description="A, B, ...")
    angle: str
    steps: list[EmailStep]
    retired: bool = Field(description="Set by the engine when a test drops this version; never by "
                                             "the Copywriter.")
    tests: str = Field(description="For a challenger: the one element it changes from the current "
                                   "winner. Empty for the first versions.")
    fill_older_files = _fill_missing(retired=False, tests="")


class PersonalizationVariable(BaseModel):
    name: str = Field(description="Placeholder name without braces, e.g. personal_line.")
    description: str
    example: str
    fallback: str = Field(description="Text used when research finds nothing true to say.")


class Sequence(BaseModel):
    campaign_name: str
    variants: list[Variant]
    personalization_variables: list[PersonalizationVariable]
    notes_for_reviewer: str


class LinkedInCopy(BaseModel):
    """LinkedIn steps for one campaign, written alongside its emails (campaigns/<c>/linkedin_copy.json)."""
    invite_note: str = Field(description="Connection note, at most 300 characters with the placeholders filled "
                                         "in; no links. Empty string to invite without a note.")
    message_1: str = Field(description="First message after they accept: 40-90 words, plain text, one easy ask.")
    message_2: str = Field(description="One follow-up if they do not answer: 20-60 words, a new angle, or empty.")
    extra_messages: list[str] = Field(description="message_3, message_4, ... in order, only when the campaign's "
                                                  "outreach steps ask for them; otherwise an empty list.")
    claims: list[Claim] = Field(description="Every factual claim in the three texts, with its proof id.")
    notes_for_reviewer: str
    fill_older_files = _fill_missing(extra_messages=[])


class CritiqueIssue(BaseModel):
    severity: Literal["block", "warn"]
    rule: str
    detail: str
    fix: str


class EmailCritique(BaseModel):
    variant_id: str
    step: int
    relevance: int = Field(description="1-5: does it speak to this persona's real situation?")
    specificity: int = Field(description="1-5: concrete, not generic?")
    clarity: int = Field(description="1-5: one idea, easy to read on a phone?")
    cta: int = Field(description="1-5: one low-friction ask?")
    tone: int = Field(description="1-5: sounds like the sender persona, not marketing?")
    issues: list[CritiqueIssue]
    unsupported_claims: list[str]


class Critique(BaseModel):
    emails: list[EmailCritique]
    summary: str


# ---------------------------------------------------------------------------
# Phase 2: Qualifier and Account Researcher outputs
# ---------------------------------------------------------------------------


class LeadAssessment(BaseModel):
    lead_key: str
    score: int = Field(description="0-100, the sum of the weights of the criteria this lead meets.")
    criteria_met: list[str] = Field(description="Names of scoring criteria the data shows are met.")
    criteria_unknown: list[str] = Field(description=(
        "Names of scoring criteria the data has no field for at all, so it cannot show them met or unmet."))
    disqualifier_hit: str = Field(description="The disqualifier that applies, or empty string.")
    reason: str = Field(description="One sentence a person can check against the lead data.")


class Assessments(BaseModel):
    assessments: list[LeadAssessment]


class VariableValue(BaseModel):
    name: str = Field(description="Placeholder name without braces, e.g. personal_line.")
    value: str = Field(description="Text for this lead, or the variable's fallback text exactly.")
    source_url: str = Field(description="URL the fact came from; empty when the fallback is used.")
    used_fallback: bool


class LeadVariables(BaseModel):
    lead_key: str
    values: list[VariableValue]
    exclude_reason: str = Field(description=(
        "Empty to email this lead. Otherwise one sentence why not: the notes show the company is a "
        "competitor or not a fit, or confirm the campaign's trigger is absent."))


class Personalization(BaseModel):
    leads: list[LeadVariables]


# ---------------------------------------------------------------------------
# Phase 3: autopilot (Campaign Strategist, Autopilot Reviewer, Reply Handler,
# Performance Analyst)
# ---------------------------------------------------------------------------


class PlannedCampaign(BaseModel):
    name: str = Field(description="Short, specific campaign name, under 60 characters.")
    priority: int = Field(description="1 = launch first.")
    goal: str
    offer_or_lead_magnet: str
    cta_type: Literal["meeting", "interest_check", "resource", "referral"]
    segment_hint: str = Field(description="Industry, size, region, persona and trigger in one line.")
    regions: list[str]
    target_contacts_per_month: int
    notes: str = Field(description="Hypothesis, lead angle and the proof ids that back it.")
    why_now: str
    expected_signal: str = Field(description="The result that would make us scale or kill this bet.")
    risks: list[str]
    campaign_type: Literal["trigger", "lookalike", "evergreen", "lead_pool"] = Field(
        description="trigger: a detectable event; lookalike: like an existing win; evergreen: a persona with a "
                    "standing pain; lead_pool: re-targets one of the lead_pools, with no new search.")
    from_pool: str = Field(description="The pool_id this campaign uses when campaign_type is lead_pool; "
                                       "otherwise an empty string.")
    channels: Literal["email", "email+linkedin", "linkedin"] = Field(
        "email", description="One of channels_available.allowed: email, email+linkedin (LinkedIn invites and "
                             "messages too) or linkedin (LinkedIn only, no emails).")
    estimated_audience: int = Field(description="How many people the lead source can likely find for this "
                                                   "slice; it should cover at least `weeks_of_sending` weeks.")
    widen_options: list[str] = Field(description="Ways to widen this same campaign when its search runs out, "
                                                 "nearest first (adjacent titles, sizes, regions).")
    fill_older_files = _fill_missing(estimated_audience=0, widen_options=[])


class CampaignPlan(BaseModel):
    campaigns: list[PlannedCampaign]
    skipped_ideas: list[str] = Field(description="Ideas considered and dropped, each with the reason.")


class Review(BaseModel):
    approve: bool
    blocking_reasons: list[str]
    notes: list[str]
    confidence: int = Field(description="1-5; 1-2 means a person should decide.")


ReplyCategory = Literal["interested", "question", "objection", "referral", "not_now", "not_interested",
                        "unsubscribe", "out_of_office", "wrong_person", "bounce_or_auto"]


class ReplyDecision(BaseModel):
    reply_id: str
    category: ReplyCategory
    summary: str = Field(description="One line: what they said.")
    answer: str = Field(description="Plain-text answer to send, or empty string when none is needed.")
    needs_human: bool
    follow_up_days: int = Field(description="Days until a follow-up for not_now / out_of_office; 0 if none.")
    referred_contact: str = Field(description="Name and email of the person they referred to, as given "
                                              "(e.g. 'Sarah Lee <sarah@acme.com>'), or empty.")
    offered_slot_ids: list[str] = Field(description="slot_id of every time your answer offers, copied from the "
                                                    "reply's calendar.free_slots; empty when the answer offers none.")
    book_slot_id: str = Field(description="slot_id from calendar.offered_before or calendar.free_slots that the "
                                          "lead clearly accepted or asked for; empty otherwise.")
    unanswered_question: str = Field(description="The lead's question, in one line, when neither the business "
                                                 "brain nor the reply's knowledge passages answer it; empty otherwise.")
    meeting_action: Literal["none", "reschedule", "cancel"] = Field(
        "none", description="Only when calendar.meeting_booked is set: 'reschedule' when they ask to move the meeting, "
                            "'cancel' when they call it off; 'none' otherwise.")
    sensitive: Literal["none", "pricing", "legal", "hostile", "existing_customer", "unsure"] = Field(
        "none", description="Why a person must answer this one: pricing the brain does not cover, a legal matter, "
                            "a hostile reply, an existing customer, or you are unsure. 'none' otherwise.")
    return_date: str = Field("", description="out_of_office only: the date they are back, as YYYY-MM-DD, when the "
                                             "message gives one; empty otherwise.")


class ReplyDecisions(BaseModel):
    decisions: list[ReplyDecision]


class FollowUpDraft(BaseModel):
    """A check-in written when a follow-up the lead asked for comes due."""
    answer: str = Field(description="Plain-text follow-up as the sender persona, 25-80 words, or empty to skip.")
    needs_human: bool = Field(description="True when a person should read it before it is sent.")


class CampaignVerdict(BaseModel):
    campaign: str
    decision: Literal["scale", "iterate_copy", "retarget", "stop", "too_early"]
    reason: str
    winning_variant: str = Field(description="Variant id that is ahead, or empty.")
    champion: str = Field(description="The version to keep as the one to beat: the clear winner, or on a "
                                          "tie the one that has run longest.")
    retire_variants: list[str] = Field(description="Versions to switch off: clear losers only, never the "
                                                   "champion.")
    next_test: str = Field(description="The ONE element the next challenger changes from the champion "
                                       "(subject, opening line, angle, offer framing or call to action), how, "
                                       "and why the numbers point there. Empty when stopping.")
    fill_older_files = _fill_missing(champion="", retire_variants=[], next_test="")


class PerformanceReport(BaseModel):
    summary: str
    verdicts: list[CampaignVerdict]
    learnings: list[str]
    next_campaign_ideas: list[str]


class WidenedSearch(BaseModel):
    """The Strategist widening a campaign whose search ran out, keeping its persona and offer."""
    search_filters: SearchFilters
    what_changed: str = Field(description="What was added or loosened, in one sentence.")
    same_persona_and_offer: bool = Field(description="False if widening would need a different persona or "
                                                     "offer; then plan a new campaign instead.")


class Challenger(BaseModel):
    """A new email version to test against the champion."""
    variant: Variant
    change: str = Field(description="The one element changed from the champion, in a few words.")
    hypothesis: str = Field(description="Why this change should get more positive replies.")


# --------------------------------------------------------------------------- team chat

ChatAgent = Literal["strategist", "intake", "icp", "reviewer", "list_builder", "qualifier", "copywriter", "critic",
                    "researcher", "personalizer", "operator", "guardian", "reply_handler", "analyst", "team"]


class ChatRoute(BaseModel):
    """Where a person's chat message goes and what they want."""
    agent: ChatAgent = Field(description="The agent the message is for; 'team' when it is general.")
    campaign: str = Field(description="The campaign slug it is about, exactly as listed, or empty.")
    intent: Literal["instruction", "question", "action", "chat"] = Field(
        description="instruction: change how an agent works; question: wants an answer; action: pause or "
                    "resume a campaign, or tell agents to go ahead with their work now; chat: greeting or thanks.")
    action: Literal["none", "pause", "resume", "go"] = Field(
        description="go: do the work now (plan a campaign, build the list, write the emails, launch...).")
    summary: str = Field(description="The instruction or question in one plain sentence, kept faithful.")


class ChatAnswer(BaseModel):
    answer: str = Field(description="Plain answer, at most 4 sentences, from the data given; say so when "
                                    "the data does not show it.")
