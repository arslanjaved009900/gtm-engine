"""Reply Handler: classifies replies and drafts the sender persona's answer."""

from __future__ import annotations

import re
from datetime import date

from gtm.agents.base import block, company_block, skill
from gtm.config import Settings
from gtm.llm import LLM
from gtm.schemas import BusinessBrain, FollowUpDraft, ReplyDecision, ReplyDecisions

# Out-of-office auto-replies are handled by these rules, without the AI. Anything that might need a person or
# an answer (they left the company, a referral, a real question) still goes to the Reply Handler.
AWAY = re.compile(r"out of (the )?office|\bOOO\b|on (annual |parental |maternity |paternity |sick )?leave|"
                  r"on (vacation|holiday)|away from (the |my )?(office|desk|email)|limited access to (my )?e-?mail|"
                  r"currently (away|travell?ing)|abwesend|abwesenheit|absent", re.I)
NOT_JUST_AWAY = re.compile(r"no longer (with|at|work)|(have|has) left|left (the company|[A-Z])|not with .{0,40} anymore|"
                           r"retired|moved (on|to a new)|new (role|position|job)|passed away|deceased|"
                           r"unsubscribe|remove me|\?", re.I)


def plain_out_of_office(r: dict, today: date) -> ReplyDecision | None:
    """A decision for a plain out-of-office auto-reply, made by rules: logged as out_of_office, no answer, a
    check-in the day after the return date when the message gives one. None for anything else (the AI reads it).
    A reply counts as automatic when our own sender flagged it, or its subject says so."""
    from gtm.providers.native import AUTO_SUBJECT, parse_return_date
    subject, text = str(r.get("subject") or ""), str(r.get("text") or "")
    if not (r.get("auto_reply") or AUTO_SUBJECT.search(subject)):
        return None
    words = f"{subject}\n{text}"
    if not AWAY.search(words) or NOT_JUST_AWAY.search(text[:2000]):
        return None
    back = r.get("return_date") or (d.isoformat() if (d := parse_return_date(words, today)) else "")
    return ReplyDecision(
        reply_id=str(r["id"]), category="out_of_office",
        summary=f"Out-of-office auto-reply{f', back {back}' if back else ''}.",
        answer="", needs_human=False, follow_up_days=0, referred_contact="", offered_slot_ids=[],
        book_slot_id="", unanswered_question="", return_date=back)


def handle_replies(llm: LLM, settings: Settings, brain: BusinessBrain, replies: list[dict],
                   company=None) -> ReplyDecisions:
    """`company`: the client's Company knowledge (gtm/knowledge.py), next to the business brain."""
    prompt = "\n\n".join([
        block("business_brain", brain),
        *company_block(company),
        block("replies", replies),
        "Classify every reply and write the answer where one is needed. "
        "Return one decision per reply, using its reply_id.",
    ])
    out = llm.structured(system=skill("reply_handler"), prompt=prompt,
                         schema=ReplyDecisions, effort=settings.effort["replies"])
    for d in out.decisions:
        # Sensitive replies (pricing, legal, hostile, existing customer, unsure) always wait for a person,
        # whatever the Reply Handler's mode: never sent on their own, even after promotion.
        if getattr(d, "sensitive", "none") != "none":
            d.needs_human = True
    return out


def write_follow_up(llm: LLM, settings: Settings, brain: BusinessBrain, follow_up: dict,
                    calendar: dict) -> FollowUpDraft:
    prompt = "\n\n".join([
        block("business_brain", brain),
        block("follow_up", follow_up),
        block("calendar", calendar),
        "Write the follow-up, or return an empty answer when one would be unwelcome.",
    ])
    return llm.structured(system=skill("follow_up"), prompt=prompt, schema=FollowUpDraft,
                          effort=settings.effort["replies"])
