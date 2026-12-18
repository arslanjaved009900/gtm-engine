"""Pipeline: each step reads approved upstream documents and saves its output.

Gates:
  G1  brain and general ICP must be approved before any campaign ICP;
      the campaign ICP must be approved before copy is written or a list is built.
  G2  the sequence is saved as a draft; a person approves it before research and launch.

Phase 2 adds list building, qualification, account research, launch and the
Deliverability Guardian. Those steps need vendor adapters (`Providers`).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from gtm import activity
from gtm.agents.copywriter import write_challenger, write_linkedin, write_sequence
from gtm.agents.critic import Verdict, critique_sequence, judge
from gtm.agents.icp import build_campaign_icp, build_general_icp
from gtm.agents.intake import build_brain, research_website
from gtm.config import Settings
from gtm.llm import LLM
from gtm.agents.qualifier import assess, score
from gtm.agents.researcher import NOTHING_FOUND, apply_values, personalize, research_account
from gtm.events import EventLog, JsonlEventLog
from gtm.guardian import Decision, GuardianState, monitor, preflight
from gtm.gates import gate
from gtm.leads import Lead, LeadStore
from gtm.listbuilder import ListBuilder, ListReport, Suppression
from gtm.signals import uses_signals
from gtm.sequence import copy_keys, email_steps_used, load as load_tree, uses_linkedin
from gtm.operator import (VAR_RE, LaunchError, LaunchRecord, build_campaign, build_sequences, campaign_daily_limit,
                          lead_payload, ready_leads, sender_first_name, sending_settings)
from gtm.sending import GAP_SETTINGS, Capacity, Schedule, plan_capacity, plan_schedule
from gtm.providers.base import Enricher, PeopleSource, Sender, Verifier
from gtm.schemas import BusinessBrain, CampaignBrief, CampaignICP, Challenger, GeneralICP, Sequence, Variant
from gtm.store import ClientStore

log = logging.getLogger(__name__)

# Files the app writes under knowledge/ that the Intake Analyst also reads: (file, document name in the prompt).
INTAKE_KNOWLEDGE = (("company.md", "company_knowledge.md"), ("website-summary.md", "website_summary.md"))
MAX_KNOWLEDGE_CHARS = 20_000      # per file, so a huge sheet cannot crowd out the rest of the prompt


def with_feedback(brief: CampaignBrief, feedback: str) -> CampaignBrief:
    """Pass a reviewer's reasons to the next version through the brief's notes (not saved)."""
    if not feedback.strip():
        return brief
    return brief.model_copy(update={"notes": f"{brief.notes}\n\nFix these problems from the last review: "
                                             f"{feedback.strip()}".strip()})


@dataclass
class CopyResult:
    sequence_version: int
    critique_version: int
    rounds: int
    verdict: Verdict


@dataclass
class Providers:
    source: PeopleSource
    enrichers: list[Enricher]
    verifier: Verifier
    sender: Sender
    companies: object | None = None      # fills lead.company_info before scoring (TregCompanyData)


@dataclass
class QualifyReport:
    assessed: int = 0
    qualified: int = 0
    rejected: int = 0


@dataclass
class ResearchReport:
    accounts: int = 0
    leads: int = 0
    with_research: int = 0
    fallbacks: int = 0
    excluded: int = 0            # research showed the lead should not be emailed
    stopped_early: str = ""       # why research stopped before the list was done
    problems: list[str] = field(default_factory=list)


@dataclass
class LaunchResult:
    campaign_id: str
    created: bool
    uploaded: int
    activated: bool
    decision: Decision
    problems: list[str] = field(default_factory=list)
    plan: str = ""                    # when and how much it sends, in words, when that changed


class Pipeline:
    def __init__(self, store: ClientStore, llm: LLM | None, settings: Settings,
                 providers: Providers | None = None, events: EventLog | None = None):
        self.store, self.llm, self.settings = store, llm, settings
        self.providers = providers
        self.events = events or JsonlEventLog(settings.data_dir)

    def intake(self, research: bool = True) -> int:
        intake = self.store.read_intake()
        notes = research_website(self.llm, self.settings, intake) if research else ""
        if notes:
            (self.store.dir / "inputs").mkdir(parents=True, exist_ok=True)
            (self.store.dir / "inputs" / "_website_research.md").write_text(notes)
        documents = [(n, t) for n, t in self.store.read_inputs() if n != "_website_research.md"]
        documents += self.knowledge_documents()
        brain = build_brain(self.llm, self.settings, intake, documents, notes)
        return self.store.save("brain", brain)

    def knowledge_documents(self) -> list[tuple[str, str]]:
        """The app's Company knowledge sheet and the website summary from a claimed website trial
        (knowledge/), for the Intake Analyst: each when present and not empty, cut to a size the prompt can hold."""
        out = []
        for filename, name in INTAKE_KNOWLEDGE:
            path = self.store.dir / "knowledge" / filename
            try:
                text = path.read_text(errors="replace").strip() if path.is_file() else ""
            except OSError:
                text = ""
            if text:
                out.append((name, text[:MAX_KNOWLEDGE_CHARS]))
        return out

    def general_icp(self) -> int:
        self.store.require_approved("brain", gate="G1")
        brain = self.store.load("brain", BusinessBrain)
        icp = build_general_icp(self.llm, self.settings, brain, self.store.read_intake(), self.chat_notes())
        return self.store.save("general_icp", icp)

    def chat_notes(self) -> str:
        """What the team told the agents in the chat (inputs/chat-notes.md), newest kept when it is long."""
        path = self.store.dir / "inputs" / "chat-notes.md"
        try:
            text = path.read_text(errors="replace").strip() if path.is_file() else ""
        except OSError:
            return ""
        return text[-MAX_KNOWLEDGE_CHARS:]

    def campaign_icp(self, campaign: str, feedback: str = "") -> int:
        activity.step("icp", "Writing the campaign target", campaign)
        self.store.require_approved("brain", gate="G1")
        self.store.require_approved("general_icp", gate="G1")
        brief = with_feedback(self._brief(campaign), feedback)
        icp = build_campaign_icp(self.llm, self.settings, self.store.load("brain", BusinessBrain),
                                 self.store.load("general_icp", GeneralICP), brief)
        return self.store.save("campaign_icp", icp, campaign=campaign)

    def write_copy(self, campaign: str, feedback: str = "") -> CopyResult:
        activity.step("copywriter", "Writing and checking the emails", campaign)
        self.store.require_approved("brain", gate="G1")
        self.store.require_approved("campaign_icp", campaign, gate="G1")
        brain = self.store.load("brain", BusinessBrain)
        cicp = self.store.load("campaign_icp", CampaignICP, campaign=campaign)
        brief = with_feedback(self._brief(campaign), feedback)

        seq: Sequence | None = None
        critique = None
        rounds = 0
        for rounds in range(1, self.settings.max_revision_rounds + 2):
            seq = write_sequence(self.llm, self.settings, brain, cicp, brief, previous=seq, critique=critique,
                                 steps=email_steps_used(load_tree(self.store.dir / "campaigns" / campaign)),
                                 signals=uses_signals(self.store.dir / "campaigns" / campaign),
                                 company=self.company_knowledge())
            critique = critique_sequence(self.llm, self.settings, seq, brain, cicp, brief)
            verdict = judge(critique, self.settings)
            log.info("Copy round %d: %s", rounds, "pass" if verdict.passed else "; ".join(verdict.reasons))
            if verdict.passed:
                break
        seq_v = self.store.save("sequence", seq, campaign=campaign)
        crit_v = self.store.save("critique", critique, campaign=campaign)
        from gtm import linkedin
        if (linkedin.linkedin_enabled(self.store.dir / "campaigns" / campaign)
                or uses_linkedin(load_tree(self.store.dir / "campaigns" / campaign))) and \
                (feedback.strip() or not linkedin.copy_approved(self.store.dir / "campaigns" / campaign)):
            try:                               # the emails stand even if the LinkedIn steps fail
                self.write_linkedin_copy(campaign, feedback=feedback, seq=seq)
            except Exception as exc:  # noqa: BLE001
                log.warning("LinkedIn copy for %s failed: %s", campaign, exc)
        return CopyResult(seq_v, crit_v, rounds, verdict)

    def write_challenger(self, campaign: str, champion_id: str, next_test: str, *, results: dict,
                         learnings: list[str], feedback: str = "") -> tuple[Variant, Verdict]:
        """Copywriter + Copy Critic: one new version that changes only `next_test` from the champion.
        The engine keeps the champion's step count, day offsets and placeholders, whatever the draft says."""
        activity.step("copywriter", "Writing a challenger to test against the winning emails", campaign)
        brain = self.store.load("brain", BusinessBrain)
        cicp = self.store.load("campaign_icp", CampaignICP, campaign=campaign)
        brief = self._brief(campaign)
        seq = self.store.load("sequence", Sequence, campaign=campaign)
        champion = next(v for v in seq.variants if v.variant_id == champion_id)
        draft: Challenger = write_challenger(self.llm, self.settings, brain, cicp, brief, seq, champion, next_test,
                                             results=results, learnings=learnings, feedback=feedback,
                                             company=self.company_knowledge())
        from gtm.capacity import next_variant_id
        v = draft.variant
        steps = [s.model_copy(update={"day_offset": c.day_offset})
                 for s, c in zip(v.steps, champion.steps)]
        variant = Variant(variant_id=next_variant_id([x.variant_id for x in seq.variants]), angle=v.angle,
                          steps=steps, retired=False, tests=draft.change or next_test)
        problems = []
        if len(v.steps) != len(champion.steps):
            problems.append(f"challenger has {len(v.steps)} emails; the champion has {len(champion.steps)}")
        allowed = {m for s in champion.steps for m in VAR_RE.findall(f"{s.subject}\n{s.body}")}
        extra = {m for s in variant.steps for m in VAR_RE.findall(f"{s.subject}\n{s.body}")} - allowed
        if extra:
            problems.append("challenger uses placeholders the leads don't have: " + ", ".join(sorted(extra)))
        trial = Sequence(campaign_name=seq.campaign_name, variants=[variant],
                         personalization_variables=seq.personalization_variables, notes_for_reviewer=draft.hypothesis)
        critique = critique_sequence(self.llm, self.settings, trial, brain, cicp, brief)
        verdict = judge(critique, self.settings)
        if problems:
            verdict = Verdict(passed=False, reasons=[*problems, *verdict.reasons])
        return variant, verdict

    def add_challenger(self, campaign: str, variant: Variant | None, retire: list[str], by: str) -> int:
        """Save the next sequence version: the dropped versions switched off, the challenger appended (so
        every version keeps its position in Instantly), approved by `by`."""
        seq = self.store.load("sequence", Sequence, campaign=campaign)
        variants = [v.model_copy(update={"retired": v.retired or v.variant_id in retire}) for v in seq.variants]
        if variant is not None:
            variants.append(variant)
        if not any(not v.retired for v in variants):
            raise LaunchError("refusing to switch off every email version")
        version = self.store.save("sequence", seq.model_copy(update={"variants": variants}), campaign=campaign)
        self.store.approve("sequence", by=by, campaign=campaign)
        return version

    def push_sequence(self, campaign: str) -> str:
        """Campaign Operator: send the approved email versions to the running Instantly campaign."""
        p = self._need_providers()
        ls = self.lead_store(campaign)
        rec = LaunchRecord(ls.dir).load()
        self.store.require_approved("sequence", campaign, gate="G2")
        version = self.store.status()[self.store.key("sequence", campaign)]["version"]
        if not rec.get("campaign_id") or rec.get("sequence_version") == version:
            return ""
        seq = self.store.load("sequence", Sequence, campaign=campaign)
        data = p.sender.update_campaign(rec["campaign_id"], {"sequences": build_sequences(seq)}) or {}
        LaunchRecord(ls.dir).save({**rec, "sequence_version": version})
        live = [v.variant_id for v in seq.variants if not v.retired]
        off = [v.variant_id for v in seq.variants if v.retired]
        self._emit("campaign.variants_updated", campaign, "campaign_operator", campaign_id=rec["campaign_id"],
                   sequence_version=version, live=live, switched_off=off)
        note = f"sending versions {', '.join(live)}" + (f"; switched off {', '.join(off)}" if off else "")
        steps = ((data.get("sequences") or [{}])[0].get("steps") or []) if isinstance(data, dict) else []
        if off and steps and not any(v.get("v_disabled") for v in (steps[0].get("variants") or [])):
            note += " (Instantly did not confirm the switch-off; check the campaign)"
        return note

    def write_linkedin_copy(self, campaign: str, feedback: str = "", seq: Sequence | None = None) -> list:
        """Copywriter: the LinkedIn invitation note and messages (campaigns/<c>/linkedin_copy.json), checked
        in code and revised until no blocking problem is left. Returns the problems still open."""
        from gtm import linkedin
        from gtm.checks import check_linkedin
        activity.step("copywriter", "Writing the LinkedIn messages", campaign)
        brain = self.store.load("brain", BusinessBrain)
        cicp = self.store.load("campaign_icp", CampaignICP, campaign=campaign)
        brief = with_feedback(self._brief(campaign), feedback)
        if seq is None and self.store.versions("sequence", campaign):   # LinkedIn-only trees have no emails
            seq = self.store.load("sequence", Sequence, campaign=campaign)
        keys = copy_keys(load_tree(self.store.dir / "campaigns" / campaign))
        copy, issues = None, None
        for _ in range(self.settings.max_revision_rounds + 1):
            copy = write_linkedin(self.llm, self.settings, brain, cicp, brief, seq, previous=copy, issues=issues,
                                  keys=keys, signals=uses_signals(self.store.dir / "campaigns" / campaign),
                                  company=self.company_knowledge())
            issues = check_linkedin(copy, brain=brain, seq=seq)
            if not any(i.severity == "block" for i in issues):
                break
        linkedin.save_copy(self.store.dir / "campaigns" / campaign, copy, issues)
        return issues

    # ======================================================================
    # Phase 2: lists and launch
    # ======================================================================
    def _emit(self, type: str, campaign: str | None, actor: str, **data) -> None:
        self.events.emit(type, client=self.store.client, campaign=campaign, actor=actor, data=data)

    def _need_providers(self) -> Providers:
        if self.providers is None:
            raise ValueError("This step needs vendor adapters (Apollo, Instantly).")
        return self.providers

    def lead_store(self, campaign: str) -> LeadStore:
        self.store.doc_dir("leads", campaign)          # validates the campaign slug
        return LeadStore(self.store.dir / "campaigns" / campaign)

    def _brief(self, campaign: str) -> CampaignBrief:
        """The campaign's brief; for an agent, its customer's active instructions are added to the notes, so
        every sub-agent that reads the brief (ICP, Copywriter) follows them."""
        from gtm.agentspec import instructions_text
        brief = CampaignBrief.model_validate(self.store.read_brief(campaign))
        extra = instructions_text(self.store.dir / "campaigns" / campaign)
        return brief.model_copy(update={"notes": f"{brief.notes}\n\n{extra}".strip()}) if extra else brief

    def company_knowledge(self):
        """The client's Company knowledge (knowledge/company.json from the app), compact; None when absent."""
        from gtm.knowledge import company_knowledge
        try:
            return company_knowledge(self.store.dir)
        except Exception as exc:  # noqa: BLE001 - the writing goes on without it
            log.warning("Could not read the company knowledge: %s", exc)
            return None

    def _instructions(self, campaign: str) -> str:
        from gtm.agentspec import instructions_text
        return instructions_text(self.store.dir / "campaigns" / campaign)

    def shared_inboxes(self, campaign: str) -> dict[str, int]:
        """For each inbox, how many live campaigns use it, this one included."""
        root, counts = self.store.dir / "campaigns", {}
        for d in sorted(root.iterdir()) if root.exists() else []:
            rec = LaunchRecord(d).load() if d.is_dir() and d.name != campaign else {}
            if rec.get("campaign_id") and rec.get("status") != "paused":
                for email in rec.get("senders") or []:
                    counts[email.lower()] = counts.get(email.lower(), 0) + 1
        return {email: n + 1 for email, n in counts.items()}

    def sending_plan(self, campaign: str, brief: CampaignBrief, senders: list[str], accounts: list,
                     per_inbox: int, leads: list[Lead]) -> tuple[Schedule | None, Capacity]:
        """Daily volume from each inbox's real Instantly limit, and the sending window from where the
        campaign's leads are (see gtm/sending.py)."""
        capacity = plan_capacity(senders, accounts, per_inbox, self.shared_inboxes(campaign))
        from gtm.agentspec import limits
        own = limits(self.store.dir / "campaigns" / campaign)["emails_per_day"]
        if own is not None:                              # an agent's own limit, never above the inboxes'
            capacity.cap_total(own)
        schedule = None
        if brief.timing_by_lead_location:
            schedule = plan_schedule([lead.location for lead in leads if lead.status in ("researched", "uploaded")],
                                     window=brief.sending_window, min_minutes=capacity.window_minutes)
        return schedule, capacity

    def _other_campaign_leads(self, campaign: str) -> list[Lead]:
        root = self.store.dir / "campaigns"
        if not root.exists():
            return []
        return [lead for d in sorted(root.iterdir()) if d.is_dir() and d.name != campaign
                for lead in LeadStore(d).load()]

    def build_list(self, campaign: str, limit: int, scout: bool = False, search: bool = True) -> ListReport:
        """List Builder: search, suppress, dedupe, enrich (waterfall), verify. With `scout`, only search
        and score a sample (the segment check): no email is looked up, so it costs little."""
        activity.step("list_builder", "Checking the segment" if scout else "Building the lead list", campaign)
        builder, icp, brief = self._list_builder(campaign, scout)
        return builder.run(icp.search_filters, brief, limit, enrich=not scout, search=search)

    def enrich_found(self, campaign: str) -> ListReport:
        """Email lookup and verification for the people this campaign already found, with no search and no AI
        (the Anthropic account is out of credit). Needs no campaign target: the people kept in the preview get
        their emails first. Where this client's list normally scores people before paying for their emails
        (a company-data source is set), only people already scored (or kept by the client) are looked up."""
        builder, _, brief = self._list_builder(campaign, scout=False, ai=False)
        only_scored = getattr(self._need_providers(), "companies", None) is not None
        ls = self.lead_store(campaign)
        leads = ls.load()
        report = ListReport()
        builder.enrich(leads, brief.max_enrichment_credits, report, only_scored=only_scored)
        ls.save(leads)
        builder.verify(leads, brief.allow_catch_all, report)
        ls.save(leads)
        self._emit("list.enriched_without_ai", campaign, "list_builder", enriched=report.enriched,
                   verified=report.verified, no_email=report.no_email, waiting=report.waiting)
        return report

    def enrich_new(self, campaign: str, leads: list[Lead]) -> ListReport:
        """Email lookup (the enrichers' waterfall, under the brief's credit cap) and verification for leads
        found outside the search, such as the Signal Scout's. Changes the leads in place; saves nothing."""
        builder, _, brief = self._list_builder(campaign, scout=False)
        report = ListReport()
        builder.enrich(leads, brief.max_enrichment_credits, report)
        builder.verify(leads, brief.allow_catch_all, report)
        return report

    def _list_builder(self, campaign: str, scout: bool,
                      ai: bool = True) -> tuple[ListBuilder, CampaignICP | None, CampaignBrief]:
        """`ai=False`: no scoring step, and no approved target needed (only enrichment of people found)."""
        from gtm.agentspec import never_contact
        from gtm.sequence import needs_email
        if ai:
            self.store.require_approved("campaign_icp", campaign, gate="G1")
        p = self._need_providers()
        brief = self._brief(campaign)
        icp = self.store.load("campaign_icp", CampaignICP, campaign=campaign) \
            if ai or self.store.versions("campaign_icp", campaign) else None
        try:
            excluded = self.store.load("general_icp", GeneralICP).excluded_domains
        except FileNotFoundError:
            excluded = []
        brain_site = self.store.load("brain", BusinessBrain).website
        suppression = Suppression.load(self.settings.data_dir / "suppression.txt",
                                       self.store.dir / "suppression.txt",
                                       extra_domains=[*excluded, brain_site])
        others = self._other_campaign_leads(campaign)   # never email one person from two campaigns
        builder = ListBuilder(
            client=self.store.client, campaign=campaign, leads=self.lead_store(campaign), source=p.source,
            enrichers=p.enrichers, verifier=p.verifier, events=self.events, suppression=suppression,
            known_keys={lead.key for lead in others},
            known_emails={lead.email for lead in others if lead.email},
            max_per_company=min(brief.max_contacts_per_company, self.settings.caps.max_contacts_per_company),
            companies=getattr(p, "companies", None),
            # Score first when a company-data source fills the facts; otherwise score after verification.
            # The segment check always scores, facts or not: deciding is its whole point.
            prequalify=(lambda leads: self._prequalify(campaign, icp, brief, leads))
            if ai and (scout or getattr(p, "companies", None) is not None) else None,
            unverified_ok=not needs_email(self.store.dir / "campaigns" / campaign),
            blocked=set(never_contact(self.store.dir / "campaigns" / campaign)))
        return builder, icp, brief

    def _gate(self, leads: list[Lead], icp: CampaignICP, report: "QualifyReport | None") -> list[Lead]:
        """Leave out, before any paid step, the leads the data already rules out (size, trigger)."""
        kept = []
        for lead in leads:
            if reason := gate(lead, icp):
                lead.reject(reason)
                if report is not None:
                    report.rejected += 1
            else:
                kept.append(lead)
        if len(kept) < len(leads):
            activity.note(f"{len(leads) - len(kept)} leads left out by the size or trigger check, at no cost")
        return kept

    def _judge(self, lead: Lead, a, icp: CampaignICP, brief: CampaignBrief, report: "QualifyReport") -> bool:
        """Apply one assessment: score it, reject below the bar or on a disqualifier. True if it fits."""
        report.assessed += 1
        lead.fit_score = score(a, icp)
        lead.fit_reasons = [a.reason, *a.criteria_met]
        if a.disqualifier_hit.strip():
            lead.reject(f"disqualified: {a.disqualifier_hit.strip()}")
            report.rejected += 1
            return False
        if lead.fit_score < brief.min_fit_score:
            lead.reject(f"fit score {lead.fit_score} < {brief.min_fit_score}")
            report.rejected += 1
            return False
        return True

    def _prequalify(self, campaign: str, icp: CampaignICP, brief: CampaignBrief, leads: list[Lead]) -> QualifyReport:
        """Score leads on company facts BEFORE paying for their emails: only fits get looked up.
        A lead that passes keeps its fit_score and skips the second scoring after verification."""
        report = QualifyReport()
        todo = self._gate([lead for lead in leads if lead.status == "found" and lead.fit_score is None],
                          icp, report)
        size = self.settings.qualify_batch_size
        activity.step("qualifier", "Scoring leads before looking up emails", campaign, total=len(todo), unit="leads")
        for i in range(0, len(todo), size):
            activity.progress(i)
            batch = todo[i:i + size]
            by_key = {a.lead_key: a for a in assess(self.llm, self.settings, icp, batch, instructions=self._instructions(campaign))}
            for lead in batch:
                a = by_key.get(lead.key)
                if a is not None and self._judge(lead, a, icp, brief, report):
                    report.qualified += 1
        if todo:
            activity.note(f"{campaign}: {report.qualified} of {report.assessed} leads fit before email lookup")
        self._emit("list.prequalified", campaign, "qualifier", **report.__dict__)
        return report

    def qualify(self, campaign: str, ai: bool = True) -> QualifyReport:
        """Qualifier: score verified leads against the campaign ICP; keep those above the bar. With `ai`
        False (the Anthropic account is out of credit) only people already scored, or kept by the client,
        move on; the others stay verified until they can be scored."""
        if not ai:
            ls, report = self.lead_store(campaign), QualifyReport()
            leads = ls.load()
            for lead in leads:
                if lead.status == "verified" and lead.fit_score is not None:
                    lead.move("qualified")
                    report.assessed += 1
                    report.qualified += 1
            if report.qualified:
                ls.save(leads)
            return report
        self.store.require_approved("campaign_icp", campaign, gate="G1")
        icp = self.store.load("campaign_icp", CampaignICP, campaign=campaign)
        brief = self._brief(campaign)
        ls = self.lead_store(campaign)
        leads = ls.load()
        report = QualifyReport()
        for lead in leads:                         # already scored before their email was looked up
            if lead.status == "verified" and lead.fit_score is not None:
                lead.move("qualified")
                report.assessed += 1
                report.qualified += 1
        if report.qualified:
            ls.save(leads)
        todo = [lead for lead in leads if lead.status == "verified"]
        companies = getattr(self.providers, "companies", None) if self.providers else None
        if todo and companies is not None:        # facts to score on (cached companies cost nothing)
            companies.describe(todo)
            ls.save(leads)
        todo = self._gate(todo, icp, report)
        ls.save(leads)
        size = self.settings.qualify_batch_size
        activity.step("qualifier", "Scoring leads against the target", campaign, total=len(todo), unit="leads")
        for i in range(0, len(todo), size):
            activity.progress(i)
            batch = todo[i:i + size]
            by_key = {a.lead_key: a for a in assess(self.llm, self.settings, icp, batch, instructions=self._instructions(campaign))}
            for lead in batch:
                a = by_key.get(lead.key)
                if a is None:
                    continue                               # not assessed: stays verified, retried next run
                if self._judge(lead, a, icp, brief, report):
                    lead.move("qualified")
                    report.qualified += 1
            ls.save(leads)                                 # checkpoint per batch
        self._emit("list.qualified", campaign, "qualifier", **report.__dict__)
        return report

    def research(self, campaign: str, max_accounts: int = 50, stop_share: float = 0.0,
                 stop_after: int = 10) -> ResearchReport:
        """Account Researcher + Personalizer: one true observation per lead, or the safe fallback.
        With `stop_share`, research stops once `stop_after` leads have been through it (this run and
        earlier ones) and more than that share were ruled out: the targeting is off, and paying to
        research the rest would mostly buy more rejections."""
        self.store.require_approved("sequence", campaign, gate="G2")
        brain = self.store.load("brain", BusinessBrain)
        icp = self.store.load("campaign_icp", CampaignICP, campaign=campaign)
        seq = self.store.load("sequence", Sequence, campaign=campaign)
        ls = self.lead_store(campaign)
        leads = ls.load()
        by_domain: dict[str, list[Lead]] = {}
        for lead in self._gate([lead for lead in leads if lead.status == "qualified"], icp, None):
            by_domain.setdefault(lead.company_domain, []).append(lead)
        ls.save(leads)
        notes_dir = ls.dir / "research"
        notes_dir.mkdir(parents=True, exist_ok=True)
        company = self.company_knowledge()
        report = ResearchReport()
        ruled_out = sum(1 for lead in leads if lead.status == "rejected" and (lead.reject_reason or "").startswith("research:"))
        passed = sum(1 for lead in leads if lead.status in ("researched", "uploaded"))
        accounts = list(by_domain.items())[:max_accounts]
        activity.step("researcher", "Researching companies and writing first lines", campaign,
                      total=len(accounts), unit="companies")
        for n, (domain, group) in enumerate(accounts):
            activity.progress(n)
            notes_path = notes_dir / f"{domain}.md"
            if notes_path.exists():
                notes = notes_path.read_text()
            else:
                notes = research_account(self.llm, self.settings, group[0], icp, brain)
                notes_path.write_text(notes)
            report.accounts += 1
            result = personalize(self.llm, self.settings, group, notes, seq.personalization_variables, icp,
                                 company=company)
            by_key = {r.lead_key: r for r in result.leads}
            for lead in group:
                why = (getattr(by_key.get(lead.key), "exclude_reason", "") or "").strip()
                if why:                                # research shows this lead should not get the email
                    lead.reject(f"research: {why}"[:300])
                    report.excluded += 1
                    continue
                problems = apply_values(lead, by_key.get(lead.key), seq.personalization_variables)
                report.problems += problems
                report.leads += 1
                if lead.fallback_variables:
                    report.fallbacks += 1
                if lead.variable_sources:
                    report.with_research += 1
                lead.move("researched")
            ls.save(leads)
            self._emit("lead.researched", campaign, "account_researcher", domain=domain, leads=len(group),
                       found=NOTHING_FOUND not in notes)
            out, kept = ruled_out + report.excluded, passed + report.leads
            if stop_share and out + kept >= stop_after and out / (out + kept) > stop_share:
                report.stopped_early = (f"research ruled out {out} of {out + kept} leads; the targeting "
                                        "is off, so the rest were not researched")
                break
        return report

    def launch(self, campaign: str, activate: bool = False, only: set[str] | None = None) -> LaunchResult:
        """Campaign Operator: create (paused), upload leads, and activate only if asked and safe. With `only`,
        upload just those addresses (an empty set creates the campaign for an outreach tree, which adds
        each lead when it reaches its first email step)."""
        activity.step("operator", "Setting up the campaign in Instantly", campaign)
        from gtm.operator import personal_shell, with_personal_placeholders
        from gtm.sequence import load as load_tree, personal_email_steps, uses_shared_email
        ls = self.lead_store(campaign)
        tree = load_tree(ls.dir)
        personal = personal_email_steps(tree)
        if personal and not uses_shared_email(tree):
            seq = personal_shell(campaign, personal)
            seq_version = 0
        else:
            self.store.require_approved("sequence", campaign, gate="G2")
            seq = self.store.load("sequence", Sequence, campaign=campaign)
            seq_version = self.store.status()[self.store.key("sequence", campaign)]["version"]
        p = self._need_providers()
        brain = self.store.load("brain", BusinessBrain)
        brief = self._brief(campaign)
        leads = ls.load()
        guard = GuardianState(ls.dir)

        accounts = p.sender.list_accounts()
        decision = preflight(caps=self.settings.caps, requested_limit=brief.daily_limit_per_inbox,
                             ceiling=guard.ceiling(brief.daily_limit_per_inbox),
                             sender_emails=brief.sender_emails, accounts=accounts,
                             leads=leads)
        guard.record(decision)
        self._emit("guardian.preflight", campaign, "deliverability_guardian", action=decision.action,
                   daily_limit=decision.daily_limit, reasons=decision.reasons)
        if decision.action == "block":
            raise LaunchError("Guardian blocked launch: " + "; ".join(decision.reasons))

        ready, problems = ready_leads(leads, seq)
        from gtm.agentspec import ContactGate
        gate = ContactGate(ls.dir)                 # an agent: never anyone rejected; checked leads only
        ready = [lead for lead in ready if gate.allows(lead)]
        if only is not None:
            ready = [lead for lead in ready if lead.email.lower() in only]
        record = LaunchRecord(ls.dir)
        rec = record.load()
        created = False
        plan_text = ""
        if not rec.get("campaign_id"):
            schedule, capacity = self.sending_plan(campaign, brief, decision.senders, accounts,
                                                   decision.daily_limit, leads)
            payload = build_campaign(name=f"{brain.company_name} | {brief.name} | seq v{seq_version}",
                                     seq=with_personal_placeholders(seq, set(personal)) if personal else seq,
                                     brief=brief, senders=decision.senders,
                                     daily_limit=decision.daily_limit, schedule=schedule,
                                     daily_total=capacity.total)
            rec = {"campaign_id": p.sender.create_campaign(payload), "sequence_version": seq_version,
                   "status": "paused", "daily_limit": decision.daily_limit, "senders": decision.senders,
                   "daily_total": capacity.total, **({"schedule": schedule.as_dict()} if schedule else {}),
                   **({"personal_steps": personal} if personal else {})}
            rec["gap"] = self._set_gap(rec["campaign_id"])
            record.save(rec)
            created = True
            plan_text = "; ".join(x for x in ((schedule.summary() if schedule else ""), capacity.summary()) if x)
            self._emit("campaign.created", campaign, "campaign_operator", campaign_id=rec["campaign_id"],
                       sequence_version=seq_version, senders=decision.senders, daily_limit=decision.daily_limit,
                       daily_total=capacity.total, schedule=rec.get("schedule"))
        elif rec.get("sequence_version") != seq_version:
            raise LaunchError(f"Instantly campaign {rec['campaign_id']} runs sequence v{rec['sequence_version']} "
                              f"but v{seq_version} is approved. Create a new campaign for the new copy.")

        first = sender_first_name(brain)
        uploaded = 0
        if ready:
            company = brief.sender_company or brain.company_name
            totals = p.sender.add_leads(rec["campaign_id"], [lead_payload(lead, first, company) for lead in ready])
            for lead in ready:
                lead.move("uploaded")
            uploaded = len(ready)
            ls.save(leads)
            self._emit("leads.uploaded", campaign, "campaign_operator", campaign_id=rec["campaign_id"],
                       count=uploaded, response=totals)
            if not created:                    # new leads may sit in other time zones: re-plan the window
                rec, plan_text = self.refresh_sending(campaign, rec, accounts, leads)

        activated = False
        if activate:
            if not any(lead.status == "uploaded" for lead in leads):
                raise LaunchError("Nothing uploaded yet; refusing to activate an empty campaign.")
            p.sender.activate(rec["campaign_id"])
            activated = True
            record.save({**rec, "status": "active"})
            self._emit("campaign.activated", campaign, "campaign_operator", campaign_id=rec["campaign_id"])
        return LaunchResult(rec["campaign_id"], created, uploaded, activated, decision, problems, plan_text)

    def _set_gap(self, campaign_id: str) -> bool:
        """9-15 minutes between two emails from one inbox. Its own update: if Instantly turns the random
        wait down, the campaign keeps everything else."""
        sender = self._need_providers().sender
        if not hasattr(sender, "update_campaign"):
            return False
        try:
            sender.update_campaign(campaign_id, GAP_SETTINGS)
            return True
        except Exception as exc:  # noqa: BLE001
            log.warning("Instantly did not take the random gap for %s: %s", campaign_id, exc)
            return False

    def refresh_sending(self, campaign: str, rec: dict, accounts: list,
                        leads: list[Lead] | None = None) -> tuple[dict, str]:
        """Bring a launched campaign's window and daily volume in line with its leads and its inboxes'
        real limits. Returns the saved record and, when something changed, what it is now in words."""
        sender = self._need_providers().sender
        if not hasattr(sender, "update_campaign"):
            return rec, ""
        brief = self._brief(campaign)
        ls = self.lead_store(campaign)
        senders = rec.get("senders") or brief.sender_emails
        per_inbox = min(rec.get("daily_limit", brief.daily_limit_per_inbox),
                        GuardianState(ls.dir).ceiling(brief.daily_limit_per_inbox))
        schedule, capacity = self.sending_plan(campaign, brief, senders, accounts, per_inbox,
                                               leads if leads is not None else ls.load())
        if rec.get("max_total") is not None:             # a Guardian slow-down caps the volume
            capacity.cap_total(rec["max_total"])
        fields: dict = {}
        if schedule and schedule.as_dict() != rec.get("schedule"):
            fields.update(sending_settings(brief, schedule))
        if capacity.total != rec.get("daily_total"):
            fields["daily_limit"] = capacity.total
        if not fields:
            return rec, ""
        sender.update_campaign(rec["campaign_id"], fields)
        rec = {**rec, "daily_total": capacity.total, **({"schedule": schedule.as_dict()} if schedule else {})}
        LaunchRecord(ls.dir).save(rec)
        self._emit("campaign.retimed", campaign, "campaign_operator", campaign_id=rec["campaign_id"],
                   schedule=rec.get("schedule"), daily_total=capacity.total)
        return rec, "; ".join(x for x in ((schedule.summary() if schedule else ""), capacity.summary()) if x)

    def guard(self, campaign: str, apply: bool = True) -> Decision:
        """Deliverability Guardian, post-launch: throttle or pause on bounce/complaint caps."""
        p = self._need_providers()
        ls = self.lead_store(campaign)
        rec = LaunchRecord(ls.dir).load()
        if not rec.get("campaign_id"):
            raise FileNotFoundError(f"{campaign} has not been launched.")
        brief = self._brief(campaign)
        state = GuardianState(ls.dir)
        stats = p.sender.campaign_stats(rec["campaign_id"])
        base = min(brief.daily_limit_per_inbox, self.settings.caps.max_daily_per_inbox)
        decision = monitor(caps=self.settings.caps, stats=stats, current_limit=state.ceiling(base),
                           base_limit=base)
        state.record(decision)
        self._emit("guardian.check", campaign, "deliverability_guardian", action=decision.action,
                   daily_limit=decision.daily_limit, reasons=decision.reasons, sent=stats.sent,
                   bounced=stats.bounced, complaints=stats.complaints)
        if apply and decision.action == "throttle" and decision.daily_limit < rec.get("daily_limit", base):
            senders = rec.get("senders") or brief.sender_emails
            # Halve what the campaign really sends (its share of the inboxes' real limits), and keep that
            # as a ceiling the sending plan never lifts; only a person's guardian-reset does.
            current = rec.get("daily_total") or campaign_daily_limit(rec.get("daily_limit", base), senders)
            total = max(1, current // 2)
            p.sender.set_daily_limit(rec["campaign_id"], total)
            rec = {**rec, "daily_limit": decision.daily_limit, "daily_total": total, "max_total": total}
            LaunchRecord(ls.dir).save(rec)
            self._emit("campaign.throttled", campaign, "deliverability_guardian", campaign_id=rec["campaign_id"],
                       daily_limit=decision.daily_limit, reasons=decision.reasons)
        if apply and decision.action == "pause" and rec.get("status") != "paused":
            p.sender.pause(rec["campaign_id"])
            LaunchRecord(ls.dir).save({**rec, "status": "paused", "paused_reason": decision.reasons})
            self._emit("campaign.paused", campaign, "deliverability_guardian", campaign_id=rec["campaign_id"],
                       reasons=decision.reasons)
        return decision
