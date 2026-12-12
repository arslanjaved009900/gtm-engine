"""Markdown views of each document, for human review at the gates."""

from __future__ import annotations

from gtm.agents.critic import average
from gtm.schemas import BusinessBrain, CampaignICP, Critique, GeneralICP, Sequence


def _list(items: list[str]) -> str:
    return "\n".join(f"- {i}" for i in items) if items else "- (none)"


def brain_md(b: BusinessBrain) -> str:
    proof = "\n".join(
        f"| {p.id} | {p.type} | {p.statement} | {p.customer}{'' if p.can_name_customer else ' (do not name)'} | {p.source} |"
        for p in b.proof_points)
    objections = "\n".join(f"- **{o.objection}** {o.approved_answer} ({', '.join(o.proof_ids) or 'no proof'})"
                           for o in b.objections)
    return f"""# Business brain: {b.company_name}

{b.one_liner}

**Offer:** {b.offer.what_we_sell} | pricing: {b.offer.pricing_model} | deal size: {b.offer.typical_deal_size} | delivery: {b.offer.delivery_model}

## Outcomes
{_list([f"{o.outcome} ({o.evidence})" for o in b.outcomes])}

## Proof points
| Id | Type | Claim copy may make | Customer | Source |
| --- | --- | --- | --- | --- |
{proof}

## Differentiators
{_list([f"vs {d.versus}: {d.difference}" for d in b.differentiators])}

## Objections and approved answers
{objections or '- (none)'}

## Forbidden claims
{_list(b.forbidden_claims)}

## Voice, sender and meeting
- Tone: {', '.join(b.tone_of_voice)}
- Sender: {b.sender_persona.name}, {b.sender_persona.title} ({b.sender_persona.notes})
- Meeting: {b.meeting.meeting_type}, {b.meeting.duration_minutes} min, {b.meeting.booking_link}

## Open questions for the client
{_list(b.open_questions)}

Sources: {', '.join(b.sources)}
"""


def general_icp_md(g: GeneralICP) -> str:
    f = g.firmographics
    personas = "\n\n".join(
        f"### {p.role}\nTitles: {', '.join(p.titles)} ({', '.join(p.seniorities)})\n\n"
        f"Pains:\n{_list(p.pains)}\n\nOutcomes they want:\n{_list(p.desired_outcomes)}\n\n"
        f"Likely objections:\n{_list(p.likely_objections)}" for p in g.buying_committee)
    return f"""# General ICP

{g.summary}

## Firmographics
- Industries: {', '.join(f.industries)}
- Employees: {', '.join(f.employee_ranges)}
- Geographies: {', '.join(f.geographies)}
- Revenue: {', '.join(f.revenue_ranges)}
- Business models: {', '.join(f.business_models)}
- Technologies: {', '.join(f.technologies)}

## Buying committee
{personas}

## Buying signals
{_list([f"{s.name}: {s.why_it_matters} (source: {s.data_source})" for s in g.positive_signals])}

## Disqualifiers
{_list(g.disqualifiers)}

## Campaign ideas
{_list(g.suggested_campaign_ideas)}

## Open questions
{_list(g.open_questions)}
"""


def campaign_icp_md(c: CampaignICP) -> str:
    sf = c.search_filters
    scoring = "\n".join(f"| {s.criterion} | {s.weight} | {s.how_to_check} |" for s in c.scoring)
    return f"""# Campaign ICP: {c.campaign_name}

**Segment:** {c.segment_definition}

**Persona:** {c.persona_role} ({', '.join(c.persona_titles)})

**Trigger:** {c.trigger.name}: {c.trigger.why_it_matters} (source: {c.trigger.data_source})

**Angle hypothesis:** {c.angle_hypothesis}

## Pains addressed
{_list(c.pains_addressed)}

Proof to use: {', '.join(c.proof_ids_to_use) or '(none)'}

## Search filters
- Titles: {', '.join(sf.person_titles)}
- Seniorities: {', '.join(sf.person_seniorities)}
- Industries / keywords: {', '.join(sf.industries_or_keywords)}
- Employees: {', '.join(sf.employee_ranges)}
- Locations: {', '.join(sf.locations)}
- Technologies: {', '.join(sf.technologies) or '(any)'}
- Job-posting keywords: {', '.join(sf.job_posting_keywords) or '(none)'}
- Exclude: {', '.join(sf.exclude_keywords) or '(none)'}

## Fit scoring (out of 100)
| Criterion | Weight | How to check |
| --- | --- | --- |
{scoring}

## Disqualifiers
{_list(c.disqualifiers)}

## Perfect fit
{c.perfect_fit_description}

## Risks
{_list(c.risks)}

## Open questions
{_list(c.open_questions)}
"""


def sequence_md(s: Sequence, critique: Critique | None = None) -> str:
    reviews = {(e.variant_id, e.step): e for e in critique.emails} if critique else {}
    out = [f"# Sequence: {s.campaign_name}\n"]
    for v in s.variants:
        out.append(f"## Variant {v.variant_id}: {v.angle}\n")
        for step in v.steps:
            out.append(f"### Step {step.step} (day +{step.day_offset}): {step.purpose}\n")
            out.append(f"**Subject:** {step.subject or '(reply in thread)'}\n")
            out.append("```\n" + step.body.strip() + "\n```\n")
            if step.claims:
                out.append("Claims: " + "; ".join(f"{c.text} [{c.proof_id}]" for c in step.claims) + "\n")
            r = reviews.get((v.variant_id, step.step))
            if r:
                out.append(f"Scores: relevance {r.relevance}, specificity {r.specificity}, clarity {r.clarity}, "
                           f"CTA {r.cta}, tone {r.tone} (avg {average(r):.1f})\n")
                for i in r.issues:
                    out.append(f"- [{i.severity}] {i.rule}: {i.detail} Fix: {i.fix}")
                out.append("")
    out.append("## Personalization variables\n")
    out.append("\n".join(f"- `{{{{{p.name}}}}}`: {p.description} e.g. \"{p.example}\" (fallback: \"{p.fallback}\")"
                         for p in s.personalization_variables))
    out.append(f"\n## Notes for reviewer\n{s.notes_for_reviewer}")
    if critique:
        out.append(f"\n## Critic summary\n{critique.summary}")
    return "\n".join(out) + "\n"
