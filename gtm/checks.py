"""Deterministic copy checks. These run in code so no prompt can talk its way past them."""

from __future__ import annotations

import re

from gtm.schemas import BusinessBrain, CampaignBrief, CritiqueIssue, EmailStep, LinkedInCopy, Sequence

STANDARD_VARIABLES = {"first_name", "last_name", "company_name", "title", "sender_first_name"}
# Filled in code for every lead from the LinkedIn signal that found it (gtm/signals.py): one plain, true
# sentence, or nothing for a lead without one. The copy may open with it on its own line.
SIGNAL_VAR = "signal_line"
SIGNAL_EXAMPLE = "Saw your comment on a post about month-end close."
VAR_RE = re.compile(r"{{\s*([a-zA-Z0-9_]+)\s*}}")
URL_RE = re.compile(r"(https?://|www\.)\S+|\b[\w-]+\.(com|io|ai|co|net|org)\b/?\S*", re.I)

# Phrases that read as mass-mailed or AI-written. Matched case-insensitively on word boundaries.
BANNED_PHRASES = [
    "hope this email finds you well", "hope this finds you well", "i hope you're doing well",
    "just following up", "just checking in", "bumping this", "circling back", "touch base",
    "quick question", "i wanted to reach out", "i'm reaching out", "game-changer", "game changer",
    "revolutionize", "revolutionary", "cutting-edge", "cutting edge", "best-in-class",
    "world-class", "synergy", "leverage", "unlock", "supercharge", "seamless", "seamlessly",
    "delve", "in today's fast-paced", "skyrocket", "10x your", "act now", "limited time",
    "don't miss out", "no obligation", "risk-free", "guaranteed",
]
SPAM_TRIGGERS = [
    "free", "100%", "$$$", "click here", "buy now", "order now", "winner", "cash", "urgent",
    "act immediately", "special promotion", "earn money", "no cost",
]

STEP1_MAX_WORDS = 90
FOLLOWUP_MAX_WORDS = 75
SUBJECT_MAX_CHARS = 45


def word_count(body: str) -> int:
    return len(VAR_RE.sub("X", body).split())


def _contains(text: str, phrase: str) -> bool:
    return re.search(r"(?<![\w])" + re.escape(phrase) + r"(?![\w])", text, re.I) is not None


def _issue(severity: str, rule: str, detail: str, fix: str) -> CritiqueIssue:
    return CritiqueIssue(severity=severity, rule=rule, detail=detail, fix=fix)


def check_email(step: EmailStep, *, brain: BusinessBrain, brief: CampaignBrief,
                allowed_vars: set[str]) -> list[CritiqueIssue]:
    issues: list[CritiqueIssue] = []
    body, subject = step.body, step.subject.strip()
    words = word_count(body)
    limit = STEP1_MAX_WORDS if step.step == 1 else FOLLOWUP_MAX_WORDS

    if words > limit:
        issues.append(_issue("warn", "length", f"{words} words; limit for this step is {limit}.",
                             f"Cut to {limit} words or fewer."))
    if step.step == 1:
        if not subject:
            issues.append(_issue("block", "subject", "Step 1 has no subject line.", "Add a 2-5 word subject."))
        if URL_RE.search(body):
            issues.append(_issue("block", "links", "Step 1 contains a link.",
                                 "Remove links from the first email; they hurt deliverability."))
    if subject:
        if re.match(r"^\s*(re|fwd?|fw)\s*:", subject, re.I):
            issues.append(_issue("block", "deceptive-subject", f"Subject '{subject}' fakes a reply or forward.",
                                 "Write an honest subject."))
        if len(subject) > SUBJECT_MAX_CHARS:
            issues.append(_issue("warn", "subject-length", f"Subject is {len(subject)} characters.",
                                 f"Keep it under {SUBJECT_MAX_CHARS} characters."))
        if "!" in subject or (subject.isupper() and len(subject) > 3):
            issues.append(_issue("warn", "subject-style", "Subject uses '!' or all caps.", "Use plain sentence case."))

    text = f"{subject}\n{body}"
    for phrase in BANNED_PHRASES:
        if _contains(text, phrase):
            issues.append(_issue("warn", "banned-phrase", f"Uses '{phrase}'.", "Rewrite in plain, specific words."))
    for word in SPAM_TRIGGERS:
        if _contains(text, word):
            issues.append(_issue("warn", "spam-trigger", f"Uses spam-trigger term '{word}'.", "Rephrase."))
    if body.count("!") > 1:
        issues.append(_issue("warn", "exclamations", "More than one '!'.", "Remove exclamation marks."))
    if re.search(r"\*\*|^\s*[-*•]\s", body, re.M):
        issues.append(_issue("warn", "formatting", "Markdown or bullet formatting in a plain-text email.",
                             "Use plain sentences."))
    if body.count("?") > 2:
        issues.append(_issue("warn", "multiple-asks", f"{body.count('?')} question marks; may hold several asks.",
                             "Keep a single question as the CTA."))

    for var in sorted(set(VAR_RE.findall(text))):
        if var not in allowed_vars:
            issues.append(_issue("block", "unknown-variable", f"Placeholder {{{{{var}}}}} is not defined.",
                                 "Use a defined variable or add it with an example and fallback."))

    proof_ids = {p.id for p in brain.proof_points}
    for claim in step.claims:
        if claim.proof_id not in proof_ids:
            issues.append(_issue("block", "unsupported-claim",
                                 f"Claim '{claim.text}' cites unknown proof id '{claim.proof_id}'.",
                                 "Cite a real proof id or remove the claim."))
    unnamed = {p.customer.lower() for p in brain.proof_points
               if not p.can_name_customer and p.customer.lower() not in {"", "anonymous", "unknown"}}
    for name in unnamed:
        if _contains(text, name):
            issues.append(_issue("block", "unnamed-customer", f"Names '{name}', which may not be named.",
                                 "Describe the customer instead, e.g. 'a 200-person fintech'."))
    for forbidden in brain.forbidden_claims:
        if forbidden.strip() and _contains(text, forbidden.strip()):
            issues.append(_issue("block", "forbidden-claim", f"Contains forbidden claim '{forbidden}'.",
                                 "Remove it."))
    if brief.cta_type != "meeting" and step.step == 1 and re.search(
            r"\b(book|schedule|grab|hop on)\b.{0,30}\b(call|meeting|demo|time|chat)\b", body, re.I):
        issues.append(_issue("warn", "cta-type", "Step 1 asks for a meeting but the brief's CTA is "
                             f"'{brief.cta_type}'.", "Ask for interest first."))
    return issues


def check_sequence(seq: Sequence, *, brain: BusinessBrain, brief: CampaignBrief
                   ) -> dict[tuple[str, int], list[CritiqueIssue]]:
    allowed = STANDARD_VARIABLES | {SIGNAL_VAR} | {v.name for v in seq.personalization_variables}
    results: dict[tuple[str, int], list[CritiqueIssue]] = {}
    for variant in seq.variants:
        for step in variant.steps:
            results[(variant.variant_id, step.step)] = check_email(
                step, brain=brain, brief=brief, allowed_vars=allowed)
    return results


# LinkedIn limits. The invitation note is LinkedIn's own 300-character cap, counted with the placeholders
# filled in; messages are kept short so they read like a person typed them.
LINKEDIN_NOTE_MAX = 300
LINKEDIN_MESSAGE_MAX = 600
LINKEDIN_FOLLOWUP_MAX = 450
TYPICAL_VALUE = "Alexandra"               # stand-in length for a placeholder with no example


def expand(template: str, examples: dict[str, str]) -> str:
    """The text with each {{variable}} replaced by its example (or a typical name), to measure length."""
    return VAR_RE.sub(lambda m: examples.get(m.group(1), TYPICAL_VALUE), template)


def check_linkedin(copy: LinkedInCopy, *, brain: BusinessBrain, seq: Sequence | None = None) -> list[CritiqueIssue]:
    """Code checks for the LinkedIn steps: length caps, no links in the invitation, known placeholders,
    and the same proof and claim rules as the emails."""
    issues: list[CritiqueIssue] = []
    pvars = seq.personalization_variables if seq else []
    allowed = STANDARD_VARIABLES | {"sender_company", SIGNAL_VAR} | {v.name for v in pvars}
    examples = {SIGNAL_VAR: SIGNAL_EXAMPLE, **{v.name: v.example for v in pvars}}
    fields = (("invite_note", copy.invite_note, LINKEDIN_NOTE_MAX), ("message_1", copy.message_1, LINKEDIN_MESSAGE_MAX),
              ("message_2", copy.message_2, LINKEDIN_FOLLOWUP_MAX),
              *((f"message_{i}", text, LINKEDIN_FOLLOWUP_MAX)
                for i, text in enumerate(getattr(copy, "extra_messages", None) or [], start=3)))
    if not copy.message_1.strip():
        issues.append(_issue("block", "linkedin-empty", "message_1 is empty.", "Write the first message."))
    for name, text, limit in fields:
        if not text.strip():
            continue
        n = len(expand(text, examples))
        if n > limit:
            issues.append(_issue("block", "linkedin-length", f"{name} is {n} characters with the placeholders "
                                 f"filled in; the limit is {limit}.", f"Cut {name} under {limit} characters."))
        if name == "invite_note" and URL_RE.search(text):
            issues.append(_issue("block", "links", "The invitation note contains a link.",
                                 "Remove the link; LinkedIn notes with links get flagged."))
        if re.search(r"\*\*|^\s*[-*•]\s", text, re.M):
            issues.append(_issue("warn", "formatting", f"{name} uses markdown or bullets.", "Use plain sentences."))
        for phrase in BANNED_PHRASES:
            if _contains(text, phrase):
                issues.append(_issue("warn", "banned-phrase", f"{name} uses '{phrase}'.", "Rewrite in plain words."))
        for var in sorted(set(VAR_RE.findall(text))):
            if var not in allowed:
                issues.append(_issue("block", "unknown-variable", f"{name}: placeholder {{{{{var}}}}} is not defined.",
                                     "Use a placeholder the emails define."))
    text = "\n".join(t for _, t, _ in fields)
    proof_ids = {p.id for p in brain.proof_points}
    for claim in copy.claims:
        if claim.proof_id not in proof_ids:
            issues.append(_issue("block", "unsupported-claim",
                                 f"Claim '{claim.text}' cites unknown proof id '{claim.proof_id}'.",
                                 "Cite a real proof id or remove the claim."))
    for p in brain.proof_points:
        name = p.customer.lower()
        if not p.can_name_customer and name not in {"", "anonymous", "unknown"} and _contains(text, name):
            issues.append(_issue("block", "unnamed-customer", f"Names '{name}', which may not be named.",
                                 "Describe the customer instead."))
    for forbidden in brain.forbidden_claims:
        if forbidden.strip() and _contains(text, forbidden.strip()):
            issues.append(_issue("block", "forbidden-claim", f"Contains forbidden claim '{forbidden}'.", "Remove it."))
    return issues
