"""Autopilot: runs a client's whole outbound program without a person in the loop.

Each run (queued hourly by the app, or right after a person acts on the page) does, in order:

  1. Replies      Approved drafts are sent (gtm/approvals.py). Reply Handler reads new replies, stops and
                  blocklists unsubscribes, marks interest in Instantly, and answers (or saves a draft, per
                  settings). Meetings are looked after: calendar changes, reminders (gtm/meetings.py).
  2. Guard        Deliverability Guardian checks every live campaign (throttle or pause); with our own
                  sender, mailbox health and weekly inbox placement tests (gtm/placement.py).
  3. Analyze      Performance Analyst, only at A/B test checkpoints (every live email version reached
                  `test_sample_per_variant` people, they had the whole sequence, plus
                  `test_reply_wait_days`): names the champion, the losers and the next test, judged on
                  meetings and cost per meeting first. Nova's weekly report on Mondays (gtm/weekly.py).
  4. Challengers  Copywriter writes one challenger (one change from the champion), the Copy Critic and
                  the Reviewer check it, the Operator adds it in Instantly and switches the losers off.
                  After `max_test_rounds` under `min_positive_reply_rate` the campaign stops.
  5. Plan         Campaign Strategist plans one big, long-lived campaign at a time, up to
                  `max_active_campaigns`: a second only once every running one has a test verdict, and
                  not within `min_days_between_new_campaigns`. It sees the inboxes' real capacity.
  6. Advance      Each campaign moves through its steps: campaign target -> review -> emails ->
                  review -> list -> qualify -> research -> launch -> activate. The Capacity Planner
                  (gtm/capacity.py) keeps `runway_days` of people ready, no more than `max_runway_days`;
                  when the search runs out the Strategist widens the same campaign (up to
                  `max_widen_rounds`) before it gives up its place.

Approvals: with `auto_approve` on, the Autopilot Reviewer replaces the person at gates G1 and G2,
but only when the code checks also pass (proof ids exist, scoring sums to 100, the Copy Critic
passed) and the reviewer is confident. Otherwise the step is redone with the reasons, up to
`max_redos` times, and then waits for a person. Approvals are recorded as "autopilot".

Agent modes (`agents` in autopilot.json, set on the Agent settings page): each agent works on its own
("auto"), asks a person first ("ask"), works only when told to in the team chat ("manual"), or does not
run ("off"); see AGENT_MODES. With the autopilot switched off, every agent that builds campaigns is
manual: the agents still answer replies (per the Reply Handler's mode) and protect the inboxes, and do
anything else only when a person tells them to go ahead in the chat.

Out of AI credit (the Anthropic account says its credit balance is too low): the run goes on without AI.
Seeding, email lookups and checks of people already found (within the credit budget), Signal Scout searches,
outreach steps and launches whose copy is already written and approved, and drafts a person approved all
run; scoring, research and personalisation, writing and reviewing targets and copy, the team chat, planning
and the Reply Handler wait (new email replies are held, and their leads get no further step). The report
names every AI step that waits.

Hard limits stay in code whatever the settings say: Deliverability Guardian caps, credit caps,
suppression, verified emails only, and the run's Claude budget and time limit.

Settings live in the client's `autopilot.json` (edited on the GTM Engine page); what happened lives
in `autopilot/status.json` (for the page) and `autopilot/log.md` (for people).
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from pydantic import BaseModel, Field, ValidationError

from gtm import activity
from gtm.agents.analyst import analyze, outcomes
from gtm.agents.critic import judge
from gtm.agents.replies import handle_replies, plain_out_of_office, write_follow_up
from gtm.agents.reviewer import review
from gtm.agents.strategist import plan_campaigns, widen_search
from gtm.capacity import Runway, checkpoint_due, daily_sends, new_people_per_day, runway, variant_stats
from gtm.leadpool import funnel, lead_pools, seed_from_pool
from gtm.leads import LeadStore, jsonl_lines, now
from gtm.operator import SETTINGS_VERSION, UNSUBSCRIBE_HEADER, LaunchError, LaunchRecord, sending_settings
from gtm.knowledge import Knowledge
from gtm.meetings import campaign_meetings, change_from_reply, thread_from_reply
from gtm.booking import BookingRules, MeetingBook, Slot, calendar_from_env, find_slots, mentions_times
from gtm.crm import Pipeline as Deals
from gtm.followups import FollowUps, out_of_office, referral_lead
from gtm.sending import GAP_SETTINGS, zone_for
from gtm.schemas import BusinessBrain, CampaignBrief, CampaignICP, Critique, GeneralICP, Review, Sequence
from gtm.store import ClientStore, GateError, slugify

log = logging.getLogger(__name__)

ACTOR = "autopilot"
ANSWERED = {"interested", "question", "objection", "referral", "not_now"}
STOP = {"unsubscribe", "not_interested"}
ANSWERED_POSITIVE = ("interested", "question", "referral")   # what counts as a positive reply
FINISH_DAYS = 14          # a 3-4 step sequence finishes within two weeks of the last upload
LOW_YIELD_SCORED = 120    # people scored before a campaign can be stopped for low yield
LOW_YIELD_RATE = 0.03     # under 3% of scored people fit: the search finds the wrong people
NO_PROGRESS_RUNS = 3      # runs in a row with no lead moving toward an upload
SCOUT_SAMPLE = 30         # people found and scored to check a new segment, before any email is written
SCOUT_MIN_CHECKED = 10    # fewer scored than this in a search that ran out: the segment is too small
SCOUT_MIN_FIT_RATE = 0.10 # under 10% of the sample fit: look for another segment
MAX_SCOUT_FAILS_PER_DAY = 3   # segments turned down in a day before the strategist waits for a person
MIN_READY_FOR_COPY = 20   # people who fit before the emails are written (fewer if no more are coming)
RESEARCH_STOP_SHARE = 0.5 # research ruling out over half the leads stops the campaign's research
PER_LEAD_CHECK_FROM = 5.0 # US$ a campaign spends before its cost per uploaded lead is checked


# The modes each agent can be set to, the first being the default. "ask" means a person approves
# (the Reviewer's approvals, the Operator's start of sending, the Reply Handler's answers as drafts);
# "manual" means the agent works only when told to go ahead in the team chat.
AGENT_MODES: dict[str, tuple[str, ...]] = {
    "strategist": ("auto", "manual"),            # plans new campaigns
    "icp": ("auto", "manual"),                   # writes each campaign's target
    "reviewer": ("auto", "ask"),                 # approves targets and emails
    "list_builder": ("auto", "manual"),          # finds people and checks their emails
    "qualifier": ("auto", "manual"),             # scores people against the target
    "copywriter": ("auto", "manual"),            # writes the emails
    "researcher": ("auto", "manual"),            # researches companies before sending
    "operator": ("auto", "ask", "manual"),       # uploads leads and starts sending
    "reply_handler": ("ask", "auto", "off"),     # answers replies (ask: drafts for a person)
    "analyst": ("auto", "off"),                  # daily results and learnings
}
# Agents that build campaigns: manual whenever the autopilot is switched off.
WORK_AGENTS = ("strategist", "icp", "list_builder", "qualifier", "copywriter", "researcher", "operator")


def research_room(rw, upload_ready: int, cfg: "AutopilotSettings") -> int:
    """People to research now: enough for the next research_runway_days of sending (never more than the lead
    runway), minus those already researched or waiting to be sent. Without a runway (no sending capacity known
    yet) one run's worth."""
    if rw is None:
        return cfg.research_accounts_per_run
    ahead = round(rw.per_day * min(cfg.research_runway_days, cfg.runway_days))
    return max(0, ahead - upload_ready)

class AutopilotSettings(BaseModel):
    """`autopilot.json`. Missing fields take these defaults."""
    enabled: bool = False
    agents: dict[str, str] = Field(default_factory=dict, description="Mode per agent (see AGENT_MODES); "
                                   "missing agents follow the older switches below.")
    auto_approve: bool = Field(True, description="Reviewer approves strategy and copy that pass every check.")
    auto_launch: bool = Field(True, description="Create the Instantly campaign and upload leads.")
    auto_activate: bool = Field(True, description="Start sending once leads are uploaded.")
    reply_mode: str = Field("draft", description="'send' answers replies; 'draft' saves answers for a person; "
                                                 "'off' leaves replies alone.")
    max_active_campaigns: int = Field(2, description="Campaigns building lists at once. A second one starts only "
                                                     "once every running campaign has had a test verdict, or "
                                                     "can't find enough people to fill the inboxes.")
    leads_per_campaign: int = Field(5000, description="Safety ceiling on one campaign's list; the lead runway "
                                                      "decides how many are actually added.")
    # Capacity Planner and testing (see gtm/capacity.py)
    runway_days: int = Field(7, description="Days of sending to keep ready in each campaign (people who fit, "
                                            "researched, or in Instantly not yet contacted).")
    max_runway_days: int = Field(14, description="Never build or research more than this many days ahead.")
    research_runway_days: int = Field(2, description="Days of sending to keep researched and personalized ahead. "
                                                     "Lists are built runway_days ahead (no AI); the per-company "
                                                     "research only for what the next days send, so a campaign that "
                                                     "stops early has not paid for research nobody reads.")
    test_sample_per_variant: int = Field(250, description="People each email version must reach before a test "
                                                          "is judged.")
    test_reply_wait_days: int = Field(3, description="Business days to wait after the sample's last email for "
                                                     "late replies.")
    max_test_rounds: int = Field(3, description="Test rounds below the success bar before a campaign stops "
                                                "and a new segment is planned.")
    min_positive_reply_rate: float = Field(0.005, description="Success bar: positive replies per person "
                                                              "contacted (0.005 = 0.5%).")
    max_widen_rounds: int = Field(2, description="Times a campaign's search is widened (same persona and "
                                                 "offer) before it gives up its place to a new campaign.")
    min_days_between_new_campaigns: int = Field(7, description="Days between two newly planned campaigns, "
                                                               "unless none is running.")
    list_batch: int = 100                 # leads per list step; scoring is cheap, the email lookup only for fits
    research_accounts_per_run: int = 40
    min_reviewer_confidence: int = 3
    max_redos: int = 2
    max_usd_per_run: float = 5.0
    # Spending limits for AI and lead data (Claude plus Treg). Hitting one pauses the work it covers.
    max_usd_per_day: float = Field(5.0, description="All campaigns together, per UTC day.")
    max_usd_per_month: float = Field(60.0, description="All campaigns together, per calendar month.")
    max_usd_per_campaign: float = Field(100.0, description="One campaign, from planning to its last upload.")
    max_usd_per_lead: float = Field(0.5, description="One campaign's spend per uploaded lead, checked once "
                                                     "it has spent $5.")
    max_minutes_per_run: float = 35.0
    guidance: str = Field("", description="Free text for the Campaign Strategist, e.g. focus or exclusions.")
    # Defaults written into every brief the strategist creates (Phase 2 fields).
    sender_emails: list[str] = Field(default_factory=list, description="Empty: pick inboxes from Instantly.")
    auto_pick_senders: bool = Field(True, description="With no sender_emails, use the healthy Instantly inboxes "
                                                      "whose domain contains sender_match.")
    sender_match: str = Field("", description="Domain text to match, e.g. 'yurocket'. Empty: the client's "
                                              "website name.")
    max_senders: int = 30
    daily_limit_per_inbox: int = 25
    max_enrichment_credits: int = 3000
    min_fit_score: int = 60
    sending_timezone: str = "America/Detroit"
    sending_window: str = "09:00-17:00"
    timing_by_lead_location: bool = Field(True, description="Send in working hours where the leads are "
                                                            "(read from their locations), not in sending_timezone.")
    sender_company: str = Field("", description="Company name the emails sign with, e.g. 'YuRocket'. Empty: "
                                                "the business profile's company name.")
    booking: BookingRules = Field(default_factory=BookingRules,
                                  description="Book meetings on the client's calendar (off until enabled).")
    follow_ups: bool = Field(True, description="Check in when a lead said 'not now', after a no-show, and turn "
                                               "referrals into leads.")
    reply_auto_promote: bool = Field(True, description="Let the Reply Handler send on its own once the client has "
                                                       "approved enough drafts unchanged (see gtm/approvals.py).")


def load_settings(store: ClientStore) -> AutopilotSettings:
    path = store.dir / "autopilot.json"
    try:
        data = json.loads(path.read_text() or "{}") if path.exists() else {}
    except ValueError as exc:
        raise ValueError(f"autopilot.json is not valid: {exc}") from exc
    # Booking can also be set as a key on the admin keys page (GTM_BOOKING_<CLIENT>, JSON), for clients
    # whose page does not write a `booking` block. autopilot.json wins when it has one.
    if "booking" not in data:
        import os
        raw = os.environ.get(f"GTM_BOOKING_{store.client.upper().replace('-', '_')}")   # per client only
        if raw:
            try:
                data["booking"] = json.loads(raw)
            except ValueError as exc:
                raise ValueError(f"GTM_BOOKING_{store.client.upper().replace('-', '_')} is not valid JSON: "
                                 f"{exc}") from exc
    try:
        return AutopilotSettings.model_validate(data)
    except ValidationError as exc:
        raise ValueError(f"autopilot.json is not valid: {exc}") from exc


def agent_mode(cfg: AutopilotSettings, agent: str) -> str:
    """The mode an agent is set to. Without an explicit choice, the older switches decide."""
    allowed = AGENT_MODES[agent]
    chosen = (cfg.agents or {}).get(agent, "")
    if chosen in allowed:
        return chosen
    if agent == "reviewer":
        return "auto" if cfg.auto_approve else "ask"
    if agent == "operator":
        return "manual" if not cfg.auto_launch else "auto" if cfg.auto_activate else "ask"
    if agent == "reply_handler":
        return {"send": "auto", "draft": "ask", "off": "off"}.get(cfg.reply_mode, "ask")
    return allowed[0]


def apply_agent_modes(cfg: AutopilotSettings) -> AutopilotSettings:
    """Carry the agents' modes into the switches the steps read."""
    reviewer, operator, replies = (agent_mode(cfg, a) for a in ("reviewer", "operator", "reply_handler"))
    return cfg.model_copy(update={
        "auto_approve": reviewer == "auto",
        "auto_launch": operator != "manual",
        "auto_activate": operator == "auto",
        "reply_mode": {"auto": "send", "ask": "draft", "off": "off"}[replies],
    })


@dataclass
class CampaignState:
    stage: str = "planned"
    waiting_for: str = ""                 # set when a person (or a key, or time) is needed
    redos: dict[str, int] = field(default_factory=dict)
    retired: bool = False
    verdict: str = ""
    filled_at: str = ""                   # when its last leads were uploaded
    updated_at: str = ""
    stop_reason: str = ""                 # why it stopped adding leads (low yield, no progress, list complete)
    list_done: bool = False               # its list is complete and live: it no longer holds a slot
    runs_no_progress: int = 0             # runs in a row in which no lead moved toward an upload
    scouted: bool = False                 # the segment check ran (or was not needed)
    scout: str = ""                       # what the segment check found
    pending_target: str = ""              # a person's chat instruction: rewrite the target with it
    pending_copy: str = ""                # a person's chat instruction: (re)write the emails with it
    go: list[str] = field(default_factory=list)   # manual agents a person told to go ahead (this run)
    widened: int = 0                      # times its search was widened (same persona and offer)
    test_round: int = 1                   # the A/B test round now running
    sample_at: str = ""                   # when every live version reached the test sample
    champion: str = ""                    # the email version the challenger has to beat
    challenger: dict = field(default_factory=dict)   # the next test the analyst asked for, until it runs
    last_verdict_at: str = ""             # when the last test checkpoint was judged


@dataclass
class RunReport:
    actions: list[str] = field(default_factory=list)
    waiting: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)      # e.g. which AI provider wrote while Claude could not

    def note(self) -> str:
        parts = [n + "." for n in dict.fromkeys(self.notes)]
        if self.actions:
            parts.append("Done: " + "; ".join(self.actions[:12]) + ("; ..." if len(self.actions) > 12 else ""))
        if self.waiting:
            parts.append("Waiting: " + "; ".join(dict.fromkeys(self.waiting)))
        if self.errors:
            parts.append("Problems: " + "; ".join(self.errors[:5]))
        return " ".join(parts) or "Nothing to do right now."


class OutOfBudget(Exception):
    """The run's Claude budget or time limit is used up; the next run continues."""


# The Anthropic account is out of credit: the AI steps wait, everything else in the run goes on.
AI_CREDIT = "the Anthropic account to have credit again"
NO_AI_GOES_ON = "finding and checking leads, and outreach already written and approved, go on"
# Steps that are AI from start to finish: skipped while there is no credit, with what waits.
AI_ONLY_STEPS = {"intake_chat": "rewriting the business profile from the team chat",
                 "icp_chat": "writing the ideal customer from the team chat",
                 "chat": "acting on the team chat", "follow_ups": "writing follow-ups",
                 "analyze": "judging the email tests", "challengers": "writing new email versions to test",
                 "plan": "planning new campaigns"}
HELD_REPLIES = "replies_held.json"   # email replies read while out of credit: their leads get no more steps


def _and(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


class Autopilot:
    def __init__(self, pipe, settings: AutopilotSettings | None = None, missing_keys: list[str] | None = None,
                 clock=time.monotonic, credit_usd_left: float | None = None, calendar=None,
                 wallclock=lambda: datetime.now(timezone.utc)):
        self.pipe, self.store = pipe, pipe.store
        self._calendar_obj = calendar          # injected in tests; otherwise read from the keys when enabled
        self.wallclock = wallclock
        self.deals = Deals(self.store.dir, clock=wallclock)
        self.cfg = apply_agent_modes(settings or load_settings(self.store))
        # What the customer's credits still cover, in USD of AI and lead-data cost (None: no credit limit).
        self.credit_usd_left = credit_usd_left
        self.missing = set(missing_keys or [])
        self.report = RunReport()
        self.clock, self.started = clock, clock()
        self.state_path = self.store.dir / "autopilot" / "status.json"
        self.state = self._load_state()
        self.plan_go = False              # a person told the Strategist to plan now (manual or switched off)
        self.no_ai = ""                   # set once the Anthropic account is out of credit: AI steps wait
        self.ai_waiting: dict[str, list[str]] = {}   # campaign ("" for the client) -> the AI work that waits
        self.shared_waiting: list[str] = []          # reasons every agent waits for (gtm/agentspec.py)

    # ------------------------------------------------------------------ agent modes
    def mode(self, agent: str) -> str:
        """The agent's mode for this run: campaign-building agents are manual while switched off."""
        if not self.cfg.enabled and agent in WORK_AGENTS:
            return "manual"
        return agent_mode(self.cfg, agent)

    def _may(self, agent: str, cs: CampaignState) -> bool:
        """Whether an agent may do its campaign step now; a manual one only when told to go ahead."""
        return self.mode(agent) != "manual" or agent in cs.go

    def _hold(self, agent: str, cs: CampaignState) -> None:
        from gtm.chat import NAMES
        why = "the autopilot is off" if not self.cfg.enabled else "it is set to manual"
        self._wait(cs, f"a person to tell @{NAMES.get(agent, agent)} to go ahead in the chat ({why})")
        return

    # ------------------------------------------------------------------ state
    def _load_state(self) -> dict:
        if self.state_path.exists():
            return json.loads(self.state_path.read_text())
        return {"campaigns": {}, "last_analysis": "", "learnings": []}

    def _campaign(self, name: str) -> CampaignState:
        raw = self.state["campaigns"].get(name) or {}
        return CampaignState(**{k: v for k, v in raw.items() if k in CampaignState.__dataclass_fields__})

    def _put(self, name: str, cs: CampaignState) -> None:
        cs.updated_at = now()
        self.state["campaigns"][name] = cs.__dict__
        # Keep status.json current during the run so the page shows each campaign's stage live.
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(json.dumps(self.state, indent=2))

    def _save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self._book_run()
        self.state["last_run"] = now()
        self.state["last_report"] = {"actions": self.report.actions, "waiting": list(dict.fromkeys(self.report.waiting)),
                                     "errors": self.report.errors, "notes": list(dict.fromkeys(self.report.notes))}
        self.state_path.write_text(json.dumps(self.state, indent=2))
        from gtm.agentspec import review, write_stats
        review(self)                                       # activity feed lines and the agents' suggestions
        write_stats(self.store.dir, self.campaigns())      # the Agents list's numbers, every run
        lines = [f"## {now()}", *(f"- note: {n}" for n in dict.fromkeys(self.report.notes)),
                 *(f"- {a}" for a in self.report.actions),
                 *(f"- waiting: {w}" for w in dict.fromkeys(self.report.waiting)),
                 *(f"- problem: {e}" for e in self.report.errors), ""]
        log_path = self.state_path.parent / "log.md"
        old = log_path.read_text().splitlines() if log_path.exists() else ["# Autopilot log", ""]
        head, body = old[:2], old[2:]
        log_path.write_text("\n".join([*head, *lines, *body][:600]) + "\n")   # newest first, bounded

    def _archive(self, kind: str, model: BaseModel) -> int:
        """Keep every plan and performance report (autopilot/<kind>/vN.json); no approval needed."""
        folder = self.store.dir / "autopilot" / kind
        folder.mkdir(parents=True, exist_ok=True)
        v = max((int(p.stem[1:]) for p in folder.glob("v*.json") if p.stem[1:].isdigit()), default=0) + 1
        (folder / f"v{v}.json").write_text(model.model_dump_json(indent=2))
        return v

    def _emit(self, type: str, campaign: str | None = None, **data) -> None:
        self.pipe.events.emit(type, client=self.store.client, campaign=campaign, actor=ACTOR, data=data)

    # ------------------------------------------------------------------ spending
    def _run_cost(self) -> float:
        """What this run has spent so far: Claude plus Treg (people search, company facts, emails)."""
        cost = float(getattr(self.pipe.llm, "cost_usd", 0) or 0)
        p = getattr(self.pipe, "providers", None)
        if p is not None:
            for part in [getattr(p, "source", None), getattr(p, "companies", None),
                         *(getattr(p, "enrichers", None) or [])]:
                micro = getattr(part, "spent_micro", 0)
                if isinstance(micro, (int, float)):
                    cost += micro / 1_000_000
        return cost

    def _ledger(self) -> dict:
        led = self.state.setdefault("spend", {})
        led.setdefault("days", {})
        led.setdefault("campaigns", {})
        return led

    def spent_today(self) -> float:
        today = datetime.now(timezone.utc).date().isoformat()
        return self._ledger()["days"].get(today, 0.0) + self._run_cost()

    def spent_this_month(self) -> float:
        month = datetime.now(timezone.utc).strftime("%Y-%m")
        days = self._ledger()["days"]
        return sum(v for d, v in days.items() if d.startswith(month)) + self._run_cost()

    def _book_run(self) -> None:
        """Add this run's spend to today's total (once), and keep two months of days."""
        if self.__dict__.get("_booked"):
            return
        self._booked = True
        led, today = self._ledger(), datetime.now(timezone.utc).date().isoformat()
        led["days"][today] = round(led["days"].get(today, 0.0) + self._run_cost(), 4)
        led["days"] = dict(sorted(led["days"].items())[-62:])

    def _campaign_spend(self, name: str, since: float) -> float:
        return self._ledger()["campaigns"].get(name, 0.0) + self._run_cost() - since

    def _over_campaign_budget(self, name: str, cs: CampaignState, since: float) -> bool:
        """Stop a campaign that costs too much: over its own limit, or too much per uploaded lead."""
        if cs.stop_reason or cs.retired:
            return False
        spent, cfg = self._campaign_spend(name, since), self.cfg
        uploaded = LeadStore(self.store.dir / "campaigns" / name).counts().get("uploaded", 0)
        if spent >= cfg.max_usd_per_campaign:
            self._stop(name, cs, f"spending limit for one campaign (${cfg.max_usd_per_campaign:.2f}) reached "
                                 f"with {uploaded} leads uploaded")
            return True
        if spent >= PER_LEAD_CHECK_FROM and spent / max(uploaded, 1) > cfg.max_usd_per_lead:
            self._stop(name, cs, f"cost per uploaded lead (${spent / max(uploaded, 1):.2f}) is over the "
                                 f"${cfg.max_usd_per_lead:.2f} limit")
            return True
        return False

    def _check_budget(self, limits: bool = True) -> None:
        """The run's own budget and time, then (with `limits`) the day's and month's spending limits.
        Replies skip the spending limits: blocking an unsubscribe must never wait for tomorrow."""
        spent = float(getattr(self.pipe.llm, "cost_usd", 0) or 0)
        if spent >= self.cfg.max_usd_per_run:
            raise OutOfBudget(f"Claude budget for this run (${self.cfg.max_usd_per_run:.2f}) used")
        if self.credit_usd_left is not None and spent + self._data_cost() >= self.credit_usd_left:
            raise OutOfBudget("the account's credits are used up: buy credits to continue")
        if limits and self.spent_today() >= self.cfg.max_usd_per_day:
            raise OutOfBudget(f"today's spending limit (${self.cfg.max_usd_per_day:.2f} for AI and lead data) "
                              "reached; work continues after midnight UTC")
        if limits and self.spent_this_month() >= self.cfg.max_usd_per_month:
            raise OutOfBudget(f"this month's spending limit (${self.cfg.max_usd_per_month:.2f} for AI and "
                              "lead data) reached; raise it on the GTM Engine page to continue")
        if (self.clock() - self.started) / 60 >= self.cfg.max_minutes_per_run:
            raise OutOfBudget(f"time limit for this run ({self.cfg.max_minutes_per_run:.0f} min) reached")

    def _data_cost(self) -> float:
        """What lead data (Treg) cost in this run, in USD."""
        providers = getattr(self.pipe, "providers", None)
        if providers is None:
            return 0.0
        parts = [getattr(providers, "source", None), getattr(providers, "companies", None),
                 *(getattr(providers, "enrichers", None) or [])]
        return sum(int(getattr(p, "spent_micro", 0) or 0) for p in parts if p is not None) / 1_000_000

    def _set_deadline(self) -> None:
        """Email lookups are one call per lead and can be slow: stop them when the run's time is up."""
        left = self.cfg.max_minutes_per_run * 60 - (self.clock() - self.started)
        providers = self.pipe.providers
        for enricher in [*(getattr(providers, "enrichers", None) or []), getattr(providers, "companies", None)]:
            if hasattr(enricher, "stop_at"):
                enricher.stop_at = time.monotonic() + max(left, 0)

    # ------------------------------------------------------------------ out of AI credit
    def _out_of_credit(self, where: str = "") -> None:
        """The Anthropic account ran out of credit: from now on this run does only what needs no AI."""
        if self.no_ai:
            return
        from gtm.llm import OUT_OF_CREDIT
        self.no_ai = OUT_OF_CREDIT
        if hasattr(self.pipe.llm, "out_of_credit"):
            self.pipe.llm.out_of_credit = True        # later calls fail at once, without a request
        log.warning("Anthropic account out of credit (seen in %s): AI steps wait, the rest goes on", where)
        self._emit("autopilot.out_of_credit", where=where)

    def _ai_wait(self, campaign: str, what: str) -> None:
        """Note one piece of AI work that waits for credit ('' campaign: the client's, not one campaign's)."""
        items = self.ai_waiting.setdefault(campaign, [])
        if what not in items:
            items.append(what)

    def _wait_all(self, reason: str) -> None:
        """A reason every agent of the client waits for: in the run report and in each agent's state."""
        self.report.waiting.append(reason)
        if reason not in self.shared_waiting:
            self.shared_waiting.append(reason)

    def _report_ai(self) -> None:
        """Say plainly which AI steps wait for credit, for the client and for each campaign."""
        if not self.no_ai:
            return
        general = self.ai_waiting.get("", [])
        self._wait_all(f"{AI_CREDIT}: it is out of credit, so the AI steps wait"
                       + (f" ({_and(general)})" if general else "")
                       + f" until it is topped up in the Claude Console (Plans & Billing); {NO_AI_GOES_ON}")
        for name, items in self.ai_waiting.items():
            if name and items:
                self.report.waiting.append(f"{name}: {AI_CREDIT} for {_and(items)}")
        from gtm.chat import post
        post(self.store, "autopilot", f"The Anthropic account is out of credit, so the AI steps wait until it is "
             f"topped up in the Claude Console (Plans & Billing). Meanwhile {NO_AI_GOES_ON}.", to="you", dedupe=True)

    def _report_fallback(self) -> None:
        """Claude could not answer and the fallback provider (ChatGPT or DeepSeek) wrote instead: say so once."""
        notices = [n for n in (getattr(self.pipe.llm, "notices", None) or []) if isinstance(n, str)]
        for line in notices:
            if line not in self.report.notes:
                self.report.notes.append(line)
        for line in notices:
            if self.no_ai or "instead" not in line:      # only the switch for the whole run is worth a message
                continue
            fix = ("Top up the Anthropic account in the Claude Console (Plans & Billing) to go back to Claude."
                   if "credit" in line else "Check the Claude key on the GTM Engine page to go back to Claude.")
            from gtm.chat import post
            post(self.store, "autopilot", f"{line}. {fix}", to="you", dedupe=True)

    # ------------------------------------------------------------------ main loop
    def run(self) -> RunReport:
        # Switched off, the agents still read the chat, answer replies and protect the inboxes; they
        # build campaigns only when told to (see mode()).
        self.plan_go = bool(self.state.pop("plan_go", False))
        if not self.cfg.enabled:
            from gtm.approvals import has_approved
            from gtm.chat import pending
            if not (pending(self.store) or self.plan_go or self.live_campaigns() or has_approved(self.store.dir)):
                self.report.waiting.append("autopilot is off: the agents act on your commands in the chat")
                return self.report
        try:
            from gtm import agentspec
            agentspec.platforms(self)          # a paused agent's email campaign stops before anything sends
            # Notes for the Intake Analyst come before the gate: the business profile is what waits for approval.
            self._step(self.intake_chat)
            self._step(self.icp_chat)
            if not (self.store.is_approved("brain") and self.store.is_approved("general_icp")):
                self._wait_all("a person to approve the business profile and the ideal customer")
                return self.report
            # Plan again after advancing: a campaign that stops or completes its list in this run
            # frees its slot, and the strategist fills it now instead of an hour later.
            for step in (self.chat, self.agent_setup, self.send_approved, self.replies, self.linkedin, self.sequences, self.meeting_updates,
                         self.follow_ups, self.meetings, self.guard, self.mailbox_health, self.analyze,
                         self.challengers, self.weekly_report, self.signals, self.plan, self.advance_all, self.plan):
                self._step(step)
        except OutOfBudget as exc:
            self._wait_all(f"the next run ({exc})")
            if "limit" in str(exc) or "out of credit" in str(exc) or "credits are used up" in str(exc):
                from gtm.chat import post
                post(self.store, "autopilot", f"Paused: {exc}.", to="you", dedupe=True)
        finally:
            self._report_fallback()
            self._report_ai()
            if not self.cfg.enabled and not self.report.actions:
                self._wait_all("autopilot is off: the agents act on your commands in the chat")
            self._save()
            from gtm.agentspec import write_waiting
            write_waiting(self)                            # what each agent waits for, in plain words
        return self.report

    def _step(self, step) -> None:
        """Run one step of the run. A failing step must not stop the others; an AI-only step waits while the
        Anthropic account is out of credit; the run's budget (OutOfBudget) stops the run."""
        if self.no_ai and step.__name__ in AI_ONLY_STEPS:
            self._ai_wait("", AI_ONLY_STEPS[step.__name__])
            return
        try:
            step()
        except OutOfBudget:
            raise
        except Exception as exc:  # noqa: BLE001 - one failing step must not stop the others
            from gtm.llm import is_out_of_credit
            if is_out_of_credit(exc):            # the AI steps wait; everything else goes on
                self._out_of_credit(step.__name__)
                if step.__name__ in AI_ONLY_STEPS:
                    self._ai_wait("", AI_ONLY_STEPS[step.__name__])
                return
            log.exception("Autopilot step %s failed", step.__name__)
            self.report.errors.append(f"{step.__name__}: {type(exc).__name__}: {exc}")

    def campaigns(self) -> list[str]:
        root = self.store.dir / "campaigns"
        if not root.exists():
            return []
        return [d.name for d in sorted(root.iterdir()) if d.is_dir() and (d / "brief.yaml").exists()]

    def live_campaigns(self) -> list[tuple[str, dict]]:
        out = []
        for name in self.campaigns():
            rec = LaunchRecord(self.store.dir / "campaigns" / name).load()
            if rec.get("campaign_id"):
                out.append((name, rec))
        return out

    def _sender(self):
        """The client's email sender (Layveo built-in, Instantly or Smartlead), or None when none is set up."""
        if getattr(self.pipe, "providers", None) is None:
            return None
        return self.pipe.providers.sender

    # ------------------------------------------------------------------ 0. team chat
    def intake_chat(self) -> None:
        """Messages to the Intake Analyst: handled on every run, whether or not the business profile and the
        ideal customer are approved and whether the autopilot is on (see ChatDesk.doc_notes)."""
        self._doc_chat("intake", "Reading notes for the business profile")

    def icp_chat(self) -> None:
        """Messages to the ICP Strategist while the ideal customer waits for approval: it writes a new version
        (once the business profile is approved). After approval its messages are about campaign targets."""
        self._doc_chat("icp", "Reading notes for the ideal customer")

    def _doc_chat(self, agent: str, title: str) -> None:
        from gtm.chat import ChatDesk, for_agent, pending
        msgs = [m for m in pending(self.store, early=True) if for_agent(m, agent)]
        if not msgs:
            return
        activity.step(agent, title)
        ChatDesk(self).doc_notes(agent, msgs)

    def chat(self) -> None:
        """New messages from the team: route them, act on them, answer them (see gtm/chat.py)."""
        from gtm.chat import ChatDesk
        activity.step("strategist", "Reading the team chat")
        ChatDesk(self).run()

    # ------------------------------------------------------------------ steps that live in their own modules
    def agent_setup(self) -> None:
        """Agents made in the app's Create Agent wizard (agent.json, see gtm/agentspec.py)."""
        from gtm import agentspec
        agentspec.sync(self)

    def signals(self) -> None:
        """Signal Scout: agents watching LinkedIn signals find their leads, once a day, before list building
        (see gtm/signals.py)."""
        from gtm.signals import run
        run(self)

    def send_approved(self) -> None:
        """Drafts a person approved in the app go out; the autonomy ladder (gtm/approvals.py)."""
        from gtm.approvals import send_approved
        send_approved(self)

    def meeting_updates(self) -> None:
        """Calendar changes and meeting reminders (gtm/meetings.py)."""
        from gtm.meetings import care
        care(self)

    def mailbox_health(self) -> None:
        """Our own sender: mailbox health and inbox placement tests (gtm/placement.py)."""
        from gtm.placement import care
        care(self)

    def weekly_report(self) -> None:
        """Nova's weekly report for the client (gtm/weekly.py)."""
        from gtm.weekly import run
        run(self)

    # ------------------------------------------------------------------ 1. replies
    def replies(self) -> None:
        activity.step("reply_handler", "Reading replies")
        sender = self._sender()
        if self.cfg.reply_mode == "off" or sender is None or not hasattr(sender, "list_replies"):
            return
        brain = self.store.load("brain", BusinessBrain)
        cal = self._booking_state(brain)
        kb = Knowledge(self.store.dir)
        for name, rec in self.live_campaigns():
            leads_by_email = {lead.email.lower(): lead for lead in
                              LeadStore(self.store.dir / "campaigns" / name).load() if lead.email}
            path = self.store.dir / "campaigns" / name / "replies.jsonl"
            seen = {json.loads(line)["reply_id"] for line in jsonl_lines(path.read_text())} \
                if path.exists() else set()
            own = {e.lower() for e in self.pipe._brief(name).sender_emails}
            told = self.pipe._instructions(name)        # an agent's customer instructions, for its replies
            new = [r for r in sender.list_replies(rec["campaign_id"])
                   if r["id"] and r["id"] not in seen and r["from"] not in own]
            self._prune_held(name, seen)
            # Plain out-of-office auto-replies: handled by rules, without the AI.
            rule_made = {r["id"]: d for r in new if (d := plain_out_of_office(r, self.wallclock().date()))}
            if rule_made:
                with path.open("a") as f:
                    for r in new:
                        if r["id"] in rule_made:
                            f.write(json.dumps(self._act_on_reply(name, rec, r, rule_made[r["id"]], leads_by_email)) + "\n")
                new = [r for r in new if r["id"] not in rule_made]
            if self.no_ai:                             # read, kept for the Reply Handler, and their leads stopped
                self._hold_replies(name, new)
                continue
            for i in range(0, len(new), 15):
                self._check_budget(limits=False)
                batch = new[i:i + 15]
                shown: dict[str, dict[str, Slot]] = {}
                items = []
                for r in batch:
                    email = (r["lead_email"] or r["from"]).lower()
                    lead = leads_by_email.get(email)
                    context, slots = self._calendar_for(cal, email, zone_for(lead.location) if lead else None)
                    shown[r["id"]] = slots
                    item = {"reply_id": r["id"], "from": r["from"], "subject": r["subject"],
                            "text": r["text"], "calendar": context}
                    if kb:
                        item["knowledge"] = kb.search(f"{r['subject']}\n{r['text']}")
                    if told:
                        item["customer_instructions"] = told
                    items.append(item)
                try:
                    decisions = handle_replies(self.pipe.llm, self.pipe.settings, brain, items,
                                               company=self.pipe.company_knowledge()).decisions
                except Exception as exc:
                    from gtm.llm import is_out_of_credit
                    if not is_out_of_credit(exc):
                        raise
                    self._out_of_credit("replies")
                    self._hold_replies(name, new[i:])
                    break
                by_id = {d.reply_id: d for d in decisions}
                with path.open("a") as f:
                    for r in batch:
                        d = by_id.get(r["id"])
                        if d is None:
                            continue
                        note = self._book_or_offer(name, cal, r, d, shown.get(r["id"], {}), brain)
                        row = self._act_on_reply(name, rec, r, d, leads_by_email)
                        if note:
                            row["booking"] = note
                        if d.unanswered_question.strip():
                            row["unanswered_question"] = d.unanswered_question.strip()
                            if kb.log_unanswered(d.unanswered_question, r["from"], name):
                                self.report.waiting.append(
                                    f"the client to answer in knowledge/unanswered.md: {d.unanswered_question.strip()}")
                        f.write(json.dumps(row) + "\n")

    def _hold_replies(self, name: str, replies: list[dict]) -> None:
        """Out of AI credit: keep new email replies for the Reply Handler (they are read again once there is
        credit) and note their senders, so no outreach step goes to someone who answered."""
        if not replies:
            return
        path = self.store.dir / "campaigns" / name / HELD_REPLIES
        try:
            held = json.loads(path.read_text()) if path.exists() else {}
        except ValueError:
            held = {}
        held = held if isinstance(held, dict) else {}
        for r in replies:
            held.setdefault(r["id"], {"from": r["from"], "lead_email": (r.get("lead_email") or r["from"]).lower(),
                                      "at": now()})
        path.write_text(json.dumps(held, indent=2))
        n = len(held)
        self._ai_wait(name, f"reading and answering {n} new repl{'y' if n == 1 else 'ies'}")

    def _prune_held(self, name: str, seen: set) -> None:
        """Held replies the Reply Handler has since logged are no longer held."""
        path = self.store.dir / "campaigns" / name / HELD_REPLIES
        if not path.exists():
            return
        try:
            held = json.loads(path.read_text())
        except ValueError:
            held = {}
        left = {k: v for k, v in held.items() if k not in seen} if isinstance(held, dict) else {}
        if not left:
            path.unlink()
        elif left != held:
            path.write_text(json.dumps(left, indent=2))

    # ------------------------------------------------------------------ 1a. LinkedIn
    def linkedin(self) -> None:
        """LinkedIn invitations, messages and replies through Unipile (see gtm/linkedin.py)."""
        from gtm.linkedin import run_linkedin
        run_linkedin(self)

    def sequences(self) -> None:
        """Campaigns with an outreach tree (sequence.json): each lead's next steps (see gtm/sequence.py)."""
        from gtm.sequence import run
        run(self)

    # ------------------------------------------------------------------ 1b. calendar
    def _calendar(self):
        if self._calendar_obj is None and self.cfg.booking.enabled:
            try:
                self._calendar_obj = calendar_from_env(self.cfg.booking, self.store.client)
            except Exception as exc:  # noqa: BLE001 - no calendar: replies wait for a person instead
                log.warning("Calendar not available: %s", exc)
        return self._calendar_obj if self.cfg.booking.enabled else None

    def _booking_state(self, brain: BusinessBrain) -> dict:
        """The calendar for this run: busy times read once, the meeting length, the offers book."""
        rules = self.cfg.booking
        minutes = rules.meeting_minutes or getattr(brain.meeting, "duration_minutes", 0) or 30
        state = {"rules": rules, "minutes": minutes, "calendar": None, "busy": [], "book": MeetingBook(self.store.dir)}
        calendar = self._calendar()
        if calendar is None:
            if rules.enabled:
                self.report.waiting.append("calendar keys, to offer and book real meeting times")
            return state
        t = self.wallclock()
        try:
            state["busy"] = calendar.busy(t, t + timedelta(days=rules.days_ahead + 1))
            state["calendar"] = calendar
        except Exception as exc:  # noqa: BLE001 - a calendar outage means people book by hand this run
            log.warning("Could not read the calendar: %s", exc)
            self.report.errors.append(f"calendar: {exc}")
        return state

    def _calendar_for(self, cal: dict, email: str, lead_tz: str | None) -> tuple[dict, dict[str, Slot]]:
        """The calendar block one reply is answered with, and the slots it may name by id."""
        rules, book = cal["rules"], cal["book"]
        shown_tz = lead_tz or rules.host_timezone
        booked = book.booked(email)
        if cal["calendar"] is None:
            return {"calendar_connected": False, "meeting_booked": bool(booked)}, {}
        t = self.wallclock()
        free = find_slots(cal["busy"], rules, now_at=t, minutes=cal["minutes"], lead_tz=lead_tz)
        offered = [s for s in book.offered(email, rules.hold_offers_hours)
                   if s.start > t + timedelta(hours=2)
                   and not any(s.start < b1 and b0 < s.end for b0, b1 in cal["busy"])]
        slots = {s.id: s for s in [*offered, *free]}
        return ({"calendar_connected": True, "meeting_minutes": cal["minutes"], "lead_timezone": shown_tz,
                 "meeting_booked": (Slot(datetime.fromisoformat(booked["start"]), datetime.fromisoformat(booked["end"]))
                                    .label(shown_tz) if booked else ""),
                 "offered_before": [{"slot_id": s.id, "when": s.label(shown_tz)} for s in offered],
                 "free_slots": [{"slot_id": s.id, "when": s.label(shown_tz)} for s in free]}, slots)

    def _book_or_offer(self, name: str, cal: dict, r: dict, d, slots: dict[str, Slot], brain) -> str:
        """Book the slot the lead accepted, or remember the slots offered. A confirmation is only ever sent
        after the booking succeeded; anything doubtful becomes a draft for a person."""
        email = (r["lead_email"] or r["from"]).lower()
        calendar, book, rules = cal["calendar"], cal["book"], cal["rules"]
        changed = change_from_reply(self, name, cal, r, d, slots)    # move or cancel a booked meeting
        if changed is not None:
            return changed
        if calendar is None:
            link = (getattr(brain.meeting, "booking_link", "") or "").strip()
            real_link = link.startswith("http")
            if d.answer.strip() and mentions_times(d.answer) and not real_link:
                d.needs_human = True
                return "no calendar connected: times in the answer need a person"
            return ""
        if d.book_slot_id and d.needs_human:
            # Flagged for a person (hostile, legal, an existing customer, unsure): never book on our own.
            return f"asked for {d.book_slot_id}; not booked because the reply needs a person"
        if d.book_slot_id:
            slot = slots.get(d.book_slot_id)
            if slot is None:
                d.needs_human = True
                return f"unknown slot {d.book_slot_id}: a person books"
            try:
                buf = timedelta(minutes=rules.buffer_minutes)
                if calendar.busy(slot.start - buf, slot.end + buf):
                    d.needs_human = True
                    return f"{slot.id} is no longer free: a person offers new times"
                title = rules.title or f"{getattr(brain.meeting, 'meeting_type', '') or 'Intro call'}: " \
                                       f"{brain.company_name} <> {email.split('@')[1]}"
                info = calendar.book(slot, title=title, attendee=email,
                                     description=f"Booked from your reply to {brain.company_name}.\n\n{d.summary}")
            except Exception as exc:  # noqa: BLE001 - never confirm a meeting that was not booked
                d.needs_human = True
                log.warning("Booking %s for %s failed: %s", slot.id, email, exc)
                return f"booking failed ({exc}): a person books"
            meeting = book.add(email, slot, info, campaign=name, title=title, thread=thread_from_reply(r))
            cal["busy"].append((slot.start, slot.end))
            self.deals.move(email, "meeting_booked", f"booked {slot.start.isoformat()}", campaign=name,
                            meeting=meeting)
            self.deals.set_next(email, "meeting", slot.start)
            FollowUps(self.store.dir, clock=self.wallclock).cancel(email, "meeting booked")
            self.report.actions.append(f"{name}: booked a meeting with {email} for {slot.label(rules.host_timezone)}")
            self._emit("meeting.booked", name, email=email, start=slot.start.isoformat())
            return f"booked {slot.id}"
        offered = [slots[i] for i in d.offered_slot_ids if i in slots]
        if d.offered_slot_ids and len(offered) != len(d.offered_slot_ids):
            d.needs_human = True
            return "the answer offers times that are not free: a person checks"
        if offered:
            book.offer(email, offered)
            self.deals.set_next(email, "waiting for them to pick a time", self.wallclock() + timedelta(days=3))
            return "offered " + ", ".join(s.id for s in offered)
        return ""

    def _act_on_reply(self, name: str, rec: dict, r: dict, d, leads_by_email: dict | None = None) -> dict:
        sender = self._sender()
        lead = r["lead_email"] or r["from"]
        row = {"reply_id": r["id"], "at": now(), "from": r["from"], "category": d.category, "summary": d.summary,
               "answer": d.answer, "needs_human": d.needs_human, "follow_up_days": d.follow_up_days,
               "referred_contact": d.referred_contact, "status": "logged", "original": r["text"][:2000],
               "subject": r["subject"], "eaccount": r.get("eaccount", ""), "lead_email": lead,
               "channel": r.get("channel") or "email", "sensitive": getattr(d, "sensitive", "none"),
               "meeting_action": getattr(d, "meeting_action", "none")}
        try:
            sender.set_interest(rec["campaign_id"], lead, d.category)
        except Exception as exc:  # noqa: BLE001 - interest marking is a nicety
            log.warning("Could not set interest for %s: %s", lead, exc)
        if d.category in STOP and lead:
            self._suppress(lead)
            if d.category == "unsubscribe":
                try:
                    sender.block(lead)
                except Exception as exc:  # noqa: BLE001 - the suppression file still protects them
                    log.warning("Could not blocklist %s: %s", lead, exc)
            row["status"] = "suppressed"
        if d.category in ANSWERED and d.answer.strip():
            from gtm.agentspec import may_answer
            if may_answer(self, name) and not d.needs_human and r.get("eaccount"):
                sender.send_reply(reply_to_id=r["id"], eaccount=r["eaccount"], subject=r["subject"], text=d.answer)
                row["status"] = "answered"
                self.report.actions.append(f"{name}: answered a {d.category.replace('_', ' ')} reply")
            else:
                row["status"] = "draft"
                self.report.waiting.append(f"a person to send {'flagged ' if d.needs_human else ''}reply drafts "
                                           f"in {name}")
        if d.category == "interested":
            self.report.actions.append(f"{name}: positive reply from {r['from']}")
        if d.category == "out_of_office":
            try:
                out_of_office(self, name, rec, r, d, lead)          # check in the day after they are back
            except Exception as exc:  # noqa: BLE001
                log.warning("Out-of-office follow-up for %s failed: %s", lead, exc)
        try:
            self._after_reply(name, r, d, lead, leads_by_email or {})
        except Exception as exc:  # noqa: BLE001 - the pipeline and follow-ups must not lose the reply itself
            log.warning("Pipeline update for %s failed: %s", lead, exc)
        self._emit("reply.handled", name, category=d.category, status=row["status"], needs_human=d.needs_human)
        return row

    def _after_reply(self, name: str, r: dict, d, lead: str, leads_by_email: dict) -> None:
        """Pipeline stage, follow-ups the lead asked for, and a referral turned into a lead."""
        known = leads_by_email.get(lead.lower())
        if known:
            self.deals.deal(lead, campaign=name, name=f"{known.first_name} {known.surname}".strip(),
                            company=known.company_name)
        self.deals.on_reply(lead, d.category, d.summary, campaign=name, needs_human=d.needs_human)
        if not self.cfg.follow_ups:
            return
        fu = FollowUps(self.store.dir, clock=self.wallclock)
        if d.category == "not_now" and d.follow_up_days > 0:
            item = fu.schedule(email=lead, campaign=name, days=d.follow_up_days, kind="not_now",
                               reason=d.summary, reply=r)
            self.deals.set_next(lead, "check in as they asked", datetime.fromisoformat(item["due"]))
        elif d.category in STOP or d.category in ("wrong_person", "interested", "question", "objection"):
            fu.cancel(lead, f"replied: {d.category}")
        if d.category == "referral" and d.referred_contact:
            self._add_referral(name, d.referred_contact, known, lead)

    def _add_referral(self, name: str, referred: str, referrer, referrer_email: str) -> None:
        new = referral_lead(referred, referrer, referrer_email)
        if new is None:
            self.deals.set_next(referrer_email, f"find an email for the referral: {referred[:80]}",
                                self.wallclock(), owner="you")
            self.report.waiting.append(f"a person to find an email for a referral in {name}")
            return
        if self._campaign(name).stop_reason:
            self.deals.set_next(referrer_email, f"contact the referral {new.email} (campaign {name} is stopped)",
                                self.wallclock(), owner="you")
            self.report.waiting.append(f"a person to contact referral {new.email} from {name}")
            return
        store = LeadStore(self.store.dir / "campaigns" / name)
        leads = store.load()
        suppressed = (self.store.dir / "suppression.txt").read_text().split() \
            if (self.store.dir / "suppression.txt").exists() else []
        if new.email in {lead.email.lower() for lead in leads} or new.email in suppressed \
                or new.email.split("@")[1] in suppressed:
            return
        verifier = self.pipe.providers.verifier
        if verifier is None:
            self.deals.set_next(referrer_email, f"verify and contact the referral {new.email}", self.wallclock(),
                                owner="you")
            self.report.waiting.append(f"an email verifier key, to add referral {new.email} in {name}")
            return
        # Verified here, so the live campaign picks it up (qualify, research, launch) even when its
        # list is already full and the list builder no longer runs.
        new.verification = verifier.verify(new.email)
        if new.verification not in ("verified", "catch_all"):
            self.report.actions.append(f"{name}: referral {new.email} not added (email {new.verification})")
            return
        new.move("verified")
        leads.append(new)
        store.save(leads)
        self.report.actions.append(f"{name}: added referral {new.email} to the list")
        self._emit("lead.referral", name, email=new.email, referred_by=referrer_email)

    # ------------------------------------------------------------------ 1c. follow-ups and meetings
    def follow_ups(self) -> None:
        """Check-ins that came due: written by the Follow-up writer, sent or drafted like any answer."""
        if not self.cfg.follow_ups or self.cfg.reply_mode == "off":
            return
        fu = FollowUps(self.store.dir, clock=self.wallclock)
        due = fu.due()
        if not due:
            return
        activity.step("reply_handler", f"Writing {len(due)} follow-ups")
        brain = self.store.load("brain", BusinessBrain)
        cal = self._booking_state(brain)
        sender = self._sender()
        for item in due:
            self._check_budget(limits=False)
            context, slots = self._calendar_for(cal, item["email"], None)
            draft = write_follow_up(self.pipe.llm, self.pipe.settings, brain,
                                    {**{k: item[k] for k in ("kind", "reason", "created_at", "due")},
                                     **({"customer_instructions": told}
                                        if (told := self.pipe._instructions(item.get("campaign") or "")) else {})},
                                    context)
            if not draft.answer.strip():
                fu.close(item, "skipped", "the writer judged a follow-up unwelcome")
                continue
            needs_human = draft.needs_human or (cal["calendar"] is None and mentions_times(draft.answer))
            row = {"reply_id": f"followup:{item['email']}:{item['due']}", "at": now(), "from": item["email"],
                   "category": f"follow_up_{item['kind']}", "summary": item["reason"], "answer": draft.answer,
                   "needs_human": needs_human, "status": "draft", "subject": item["subject"],
                   "reply_to_id": item["reply_id"], "eaccount": item["eaccount"]}
            from gtm.agentspec import may_answer
            if (may_answer(self, item["campaign"]) and not needs_human and sender is not None
                    and item["reply_id"] and item["eaccount"]):
                sender.send_reply(reply_to_id=item["reply_id"], eaccount=item["eaccount"],
                                  subject=item["subject"], text=draft.answer)
                row["status"] = "answered"
                self.report.actions.append(f"{item['campaign']}: sent a {item['kind'].replace('_', ' ')} "
                                           f"follow-up to {item['email']}")
            else:
                self.report.waiting.append(f"a person to send follow-up drafts in {item['campaign']}")
            path = self.store.dir / "campaigns" / item["campaign"] / "replies.jsonl"
            if path.parent.exists():
                with path.open("a") as f:
                    f.write(json.dumps(row) + "\n")
            fu.close(item, row["status"])
            self.deals.set_next(item["email"], "waiting for their answer", self.wallclock() + timedelta(days=5))

    def meetings(self) -> None:
        """Meetings that ended: ask a person once whether the lead showed up (see `gtm meeting`)."""
        book = MeetingBook(self.store.dir)
        changed = False
        for m in book.ended_unanswered(self.wallclock()):
            if m.get("asked"):
                continue
            m["asked"] = now()
            changed = True
            self.deals.set_next(m["email"], "did they show up? run `gtm meeting ... held|no-show`",
                                self.wallclock(), owner="you")
            self.report.waiting.append(f"a person to say whether {m['email']} showed up")
        if changed:
            book.save()

    def _suppress(self, value: str) -> None:
        path = self.store.dir / "suppression.txt"
        existing = set(path.read_text().split()) if path.exists() else set()
        if value.lower() not in existing:
            with path.open("a") as f:
                f.write(value.lower() + "\n")

    # ------------------------------------------------------------------ 2. guard
    def guard(self) -> None:
        activity.step("guardian", "Checking bounces and sending health")
        if self._sender() is None:
            return
        for name, rec in self.live_campaigns():
            self._apply_settings(name, rec)
            if rec.get("status") == "paused":
                continue
            d = self.pipe.guard(name)
            if d.action in ("pause", "throttle"):
                self.report.actions.append(f"{name}: Guardian {d.action}d sending ({'; '.join(d.reasons)})")
            if d.action == "pause":
                self.report.waiting.append(f"a person to check {name}, paused for bounces or complaints")

    def _accounts(self) -> list:
        """The client's Instantly inboxes with their real daily limits, read once per run."""
        if getattr(self, "_account_list", None) is None:
            self._account_list = self._sender().list_accounts()
        return self._account_list

    def _apply_settings(self, name: str, rec: dict) -> None:
        """Keep a live campaign's sending window and daily volume in line with where its leads are and
        its inboxes' real limits (every run, changed only when they differ), and once per settings
        version the 9-15 minute spacing and the opt-out header. Notes its Instantly workspace so the app
        can subscribe it to reply webhooks."""
        sender = self._sender()
        if not hasattr(sender, "update_campaign"):
            return
        try:
            new, text = self.pipe.refresh_sending(name, rec, self._accounts())
            rec.update(new)
            if text:
                self.report.actions.append(f"{name}: {text}")
        except Exception as exc:  # noqa: BLE001 - a settings refresh must not stop the guard
            log.warning("Could not update %s sending plan: %s", name, exc)
        if rec.get("settings_version", 0) >= SETTINGS_VERSION:
            return
        data: dict = {}
        if not rec.get("schedule"):            # no lead locations to go by: the brief's regions decide
            try:
                data = sender.update_campaign(rec["campaign_id"], sending_settings(self.pipe._brief(name))) or {}
            except Exception as exc:  # noqa: BLE001
                log.warning("Could not update %s sending hours: %s", name, exc)
                return
        try:                                   # separate calls: a rejected field must not undo the others
            data = sender.update_campaign(rec["campaign_id"], GAP_SETTINGS) or data
            gap = True
        except Exception as exc:  # noqa: BLE001
            log.warning("Instantly did not take the random gap for %s: %s", name, exc)
            gap = False
        header = bool(rec.get("unsubscribe_header"))
        if not header:
            try:
                data = sender.update_campaign(rec["campaign_id"], UNSUBSCRIBE_HEADER) or data
                header = True
            except Exception as exc:  # noqa: BLE001
                log.warning("Instantly did not take the unsubscribe header for %s: %s", name, exc)
        rec.update(settings_version=SETTINGS_VERSION, unsubscribe_header=header, gap=gap,
                   **({"organization": data["organization"]} if isinstance(data, dict) and data.get("organization")
                      else {}))
        LaunchRecord(self.store.dir / "campaigns" / name).save(rec)
        self.report.actions.append(
            f"{name}: " + ("9-15 minutes between emails from each inbox" if gap else
                           "Instantly did not take the random gap; emails stay 9 minutes apart")
            + ("" if header else "; Instantly did not take the unsubscribe header"))

    # ------------------------------------------------------------------ 3. analyze
    def analyze(self) -> None:
        """Performance Analyst, only at test checkpoints: when every live email version of a campaign has
        reached test_sample_per_variant people, they have had the whole sequence, and test_reply_wait_days
        business days have passed for late replies (gtm/capacity.py). No model call before that."""
        if self.mode("analyst") == "off" or not self.cfg.enabled:
            return
        sender = self._sender()
        if sender is None:
            return
        activity.step("analyst", "Checking which campaigns have enough results to judge")
        cfg, rows = self.cfg, []
        meetings = campaign_meetings(self.store.dir)
        for name, rec in self.live_campaigns():
            cs = self._campaign(name)
            if cs.retired or rec.get("status") != "active" or not self.store.versions("sequence", name):
                continue
            seq = self.store.load("sequence", Sequence, campaign=name)
            live = [i for i, v in enumerate(seq.variants) if not v.retired]
            per = variant_stats(sender.step_stats(rec["campaign_id"]) if hasattr(sender, "step_stats") else [],
                                len(seq.variants))
            if not live or any(per[i]["contacted"] < cfg.test_sample_per_variant for i in live):
                continue
            if not cs.sample_at:
                cs.sample_at = now()
                self._put(name, cs)
            due, when = checkpoint_due(cs.sample_at, sequence_days(seq), cfg.test_reply_wait_days)
            if not due:
                cs.stage = f"testing: judged on {when:%b %d}"
                self._put(name, cs)
                continue
            stats = sender.campaign_stats(rec["campaign_id"])
            replies = self._reply_counts(name)
            positive = sum(replies.get(k, 0) for k in ANSWERED_POSITIVE)
            contacted = sum(p["contacted"] for p in per) or stats.sent
            icp = self.store.load("campaign_icp", CampaignICP, campaign=name)
            rows.append({
                "campaign": name, "segment": icp.segment_definition, "persona": icp.persona_role,
                "trigger": icp.trigger.name, "angle": icp.angle_hypothesis,
                "test_round": cs.test_round, "rounds_allowed": cfg.max_test_rounds, "champion": cs.champion,
                "versions": [{"variant_id": v.variant_id, "angle": v.angle, "tests": v.tests,
                              "switched_off": v.retired, **per[i],
                              "reply_rate": round(per[i]["replies"] / per[i]["contacted"], 4) if per[i]["contacted"] else 0}
                             for i, v in enumerate(seq.variants)],
                "contacted": contacted, "sent": stats.sent, "replies": stats.replies, "bounced": stats.bounced,
                "unsubscribed": stats.unsubscribed, "complaints": stats.complaints,
                "positive_reply_rate": round(positive / contacted, 4) if contacted else 0,
                "reply_categories": replies,
                **outcomes(meetings.get(name), self._ledger()["campaigns"].get(name, 0.0), replies),
                "positive_replies": positive,
                **({"customer_instructions": told} if (told := self.pipe._instructions(name)) else {})})
        if not rows:
            return
        self._check_budget()
        activity.step("analyst", f"Judging {len(rows)} campaign test(s)")
        report = analyze(self.pipe.llm, self.pipe.settings, rows, self.state.get("learnings", []),
                         rules={"sample_per_version": cfg.test_sample_per_variant,
                                "rounds_allowed": cfg.max_test_rounds,
                                "success_bar_positive_reply_rate": cfg.min_positive_reply_rate})
        self._archive("performance", report)
        self.state["learnings"] = report.learnings[:30]
        self.state["last_analysis"] = now()
        by_name = {r["campaign"]: r for r in rows}
        for v in report.verdicts:
            row = by_name.get(v.campaign)
            if row is None:
                continue
            self._apply_verdict(v.campaign, v, row)
        self.report.actions.append(f"judged {len(rows)} campaign test(s): {report.summary[:160]}")

    def _apply_verdict(self, name: str, v, row: dict) -> None:
        cfg, cs = self.cfg, self._campaign(name)
        round_no = cs.test_round
        cs.verdict, cs.last_verdict_at, cs.sample_at = f"round {round_no}: {v.decision}: {v.reason}", now(), ""
        cs.test_round = round_no + 1
        ids = [x["variant_id"] for x in row["versions"] if not x["switched_off"]]
        champion = v.champion if v.champion in ids else (v.winning_variant if v.winning_variant in ids else
                                                         (cs.champion if cs.champion in ids else ids[0]))
        below = row["positive_reply_rate"] < cfg.min_positive_reply_rate
        if v.decision == "stop" or (round_no >= cfg.max_test_rounds and below):
            why = v.reason if v.decision == "stop" else (
                f"{round_no} test round(s) and the best positive reply rate is {row['positive_reply_rate']:.2%}, "
                f"under the {cfg.min_positive_reply_rate:.1%} bar")
            self._put(name, cs)
            self._stop(name, cs, f"test verdict: {why}")
            self._put(name, cs)
            return
        cs.champion = champion
        if v.decision == "retarget":
            cs.pending_target = f"The test results say the list is off: {v.reason}"
        retire = [x for x in v.retire_variants if x in ids and x != champion]
        if v.decision in ("iterate_copy", "scale", "retarget") and (v.next_test or retire):
            cs.challenger = {"champion": champion, "retire": retire, "next_test": v.next_test,
                             "results": {"round": round_no, "versions": row["versions"],
                                         "positive_reply_rate": row["positive_reply_rate"]}}
        self._put(name, cs)
        self._emit("campaign.judged", name, round=round_no, decision=v.decision, champion=champion,
                   retire=retire, next_test=v.next_test)

    def challengers(self) -> None:
        """Copywriter writes the challenger the Analyst asked for (one change from the champion), the Copy
        Critic and the Reviewer check it, and the Operator adds it to the running Instantly campaign and
        switches the losers off."""
        for name, rec in self.live_campaigns():
            cs = self._campaign(name)
            if not cs.challenger or cs.retired:
                continue
            try:
                self._run_challenger(name, cs)
            except OutOfBudget:
                raise
            except Exception as exc:  # noqa: BLE001 - one campaign's test must not stop the others
                log.exception("Challenger for %s failed", name)
                self.report.errors.append(f"{name}: challenger: {type(exc).__name__}: {exc}")
            self._put(name, cs)

    def _run_challenger(self, name: str, cs: CampaignState) -> None:
        c = cs.challenger
        variant = None
        if c.get("next_test"):
            if not self._may("copywriter", cs):
                return self._hold("copywriter", cs)
            self._check_budget()
            feedback = ""
            for _ in range(self.cfg.max_redos + 1):
                variant, verdict = self.pipe.write_challenger(name, c["champion"], c["next_test"],
                                                              results=c.get("results") or {},
                                                              learnings=self.state.get("learnings", []),
                                                              feedback=feedback)
                if verdict.passed:
                    break
                feedback = "; ".join(verdict.reasons)
                variant = None
            if variant is None:
                self.report.actions.append(f"{name}: the challenger didn't pass the Copy Critic ({feedback[:160]}); "
                                           "the champion keeps running alone this round")
            elif self.mode("reviewer") != "auto" and "reviewer" not in cs.go and "copywriter" not in cs.go:
                return self._wait(cs, f"a person to approve the new challenger email version ({variant.tests}): "
                                      "tell @Copywriter to go ahead in the chat")
            elif self.mode("reviewer") == "auto":
                r = self._review_challenger(name, variant)
                if not r.approve or r.confidence < self.cfg.min_reviewer_confidence:
                    self.report.actions.append(f"{name}: the reviewer turned the challenger down "
                                               f"({'; '.join(r.blocking_reasons or r.notes)[:160]})")
                    variant = None
        version = self.pipe.add_challenger(name, variant, c.get("retire") or [], by=ACTOR)
        note = self.pipe.push_sequence(name)
        cs.challenger, cs.waiting_for = {}, ""
        self.report.actions.append(f"{name}: test round {cs.test_round} started"
                                   + (f" with challenger {variant.variant_id} ({variant.tests})" if variant else "")
                                   + f"; emails v{version}: {note}")

    def _review_challenger(self, name: str, variant) -> Review:
        seq = self.store.load("sequence", Sequence, campaign=name)
        champion = next(v for v in seq.variants if v.variant_id == self._campaign(name).champion)
        doc = seq.model_copy(update={"variants": [champion, variant],
                                     "notes_for_reviewer": f"Challenger {variant.variant_id} tests: {variant.tests}. "
                                                           "Judge only whether it is safe and good to send."})
        context = {"business_brain": self.store.load("brain", BusinessBrain),
                   "general_icp": self.store.load("general_icp", GeneralICP),
                   "campaign_brief": self.pipe._brief(name),
                   "campaign_icp": self.store.load("campaign_icp", CampaignICP, campaign=name)}
        self._check_budget()
        return review(self.pipe.llm, self.pipe.settings, kind="sequence", document=doc, context=context)

    def _reply_counts(self, name: str) -> dict[str, int]:
        path = self.store.dir / "campaigns" / name / "replies.jsonl"
        counts: dict[str, int] = {}
        if path.exists():
            for line in jsonl_lines(path.read_text()):
                if line.strip():
                    c = json.loads(line)["category"]
                    counts[c] = counts.get(c, 0) + 1
        return counts

    # ------------------------------------------------------------------ 4. plan
    def active(self) -> list[str]:
        """Campaigns that still hold a slot. One whose list is complete and live (list_done) stops holding
        one: Instantly keeps sending and replies are still handled. One whose last leads were uploaded
        over FINISH_DAYS ago has finished its sequence and is retired."""
        out = []
        cutoff = datetime.now(timezone.utc) - timedelta(days=FINISH_DAYS)
        for n in self.campaigns():
            cs = self._campaign(n)
            if not cs.retired and cs.filled_at and datetime.fromisoformat(cs.filled_at) < cutoff:
                cs.retired, cs.verdict = True, cs.verdict or "finished: every lead went through the sequence"
                self._put(n, cs)
            if not cs.retired and not cs.list_done:
                out.append(n)
        return out

    def plan(self) -> None:
        if self.mode("strategist") == "manual" and not self.plan_go:
            return
        activity.step("strategist", "Planning the next campaigns")
        active = self.active()
        open_slots = self.cfg.max_active_campaigns - len(active)
        told = self.mode("strategist") == "manual"
        if told:
            open_slots = min(max(open_slots, 0), 1)    # told to go ahead: one new campaign
            self.plan_go = False if open_slots else self.plan_go
        if open_slots <= 0:
            return
        if active and not told:
            # Fewer, bigger campaigns: a second one starts only after every running campaign has a test
            # verdict (or has given up its place), and not within min_days_between_new_campaigns.
            unproven = [n for n in active if not self._campaign(n).last_verdict_at]
            if unproven:
                return
            last = self.state.get("last_planned_at") or ""
            if last and datetime.fromisoformat(last) > datetime.now(timezone.utc) - timedelta(
                    days=self.cfg.min_days_between_new_campaigns):
                return
        open_slots = 1                             # one new campaign at a time
        today = datetime.now(timezone.utc).date().isoformat()
        if self.state.get("scout_failures", []).count(today) >= MAX_SCOUT_FAILS_PER_DAY:
            self.report.waiting.append(f"a person: {MAX_SCOUT_FAILS_PER_DAY} planned segments had too few people "
                                       "who fit today; add guidance on the GTM Engine page, or the strategist "
                                       "tries again tomorrow")
            return
        self._check_budget()
        existing = []
        for n in self.campaigns():
            cs = self._campaign(n)
            existing.append({"name": n, "brief": self.store.read_brief(n), "stage": cs.stage,
                             "retired": cs.retired, "verdict": cs.verdict, "stop_reason": cs.stop_reason,
                             "segment_check": cs.scout,
                             "funnel": funnel(self.store.dir / "campaigns" / n)})
        from gtm import linkedin, sequence
        from gtm.setup import for_autopilot
        setup = for_autopilot(self)                # plan only the channels the client has connected
        pools = lead_pools(self.store.dir)
        source = getattr(getattr(self.pipe.providers, "source", None), "name", "")
        said = self.state.get("chat_guidance", [])
        guidance = self.cfg.guidance + ("\nFrom the team chat (newest last):\n" + "\n".join(f"- {g}" for g in said)
                                        if said else "")
        plan = plan_campaigns(self.pipe.llm, self.pipe.settings, self.store.load("brain", BusinessBrain),
                              self.store.load("general_icp", GeneralICP), existing=existing,
                              learnings=self.state.get("learnings", []), how_many=open_slots,
                              guidance=guidance.strip(), lead_pools=pools, lead_source=source,
                              capacity={**self.capacity(), "weeks_of_sending": 6,
                                        "campaigns_running": len(active)},
                              linkedin=setup.linkedin_ready, channels=setup.channels(),
                              setup=setup.describe())
        pool_ids = {p["pool_id"] for p in pools}
        self._archive("plans", plan)
        taken = set(self.campaigns())
        for pc in sorted(plan.campaigns, key=lambda c: c.priority)[:open_slots]:
            slug = slugify(pc.name)[:60].strip("-")
            if slug in taken:
                continue
            brief = CampaignBrief(
                name=pc.name, goal=pc.goal, offer_or_lead_magnet=pc.offer_or_lead_magnet, cta_type=pc.cta_type,
                segment_hint=pc.segment_hint, regions=pc.regions or ["United States"],
                target_contacts_per_month=pc.target_contacts_per_month,
                notes=f"{pc.notes}\nWhy now: {pc.why_now}\nScale or kill when: {pc.expected_signal}",
                max_enrichment_credits=self.cfg.max_enrichment_credits, min_fit_score=self.cfg.min_fit_score,
                sender_emails=self.cfg.sender_emails, daily_limit_per_inbox=self.cfg.daily_limit_per_inbox,
                sending_timezone=self.cfg.sending_timezone, sending_window=self.cfg.sending_window,
                timing_by_lead_location=self.cfg.timing_by_lead_location,
                sender_company=self.cfg.sender_company)
            folder = self.store.dir / "campaigns" / slug
            folder.mkdir(parents=True, exist_ok=True)
            # JSON is valid YAML: the engine reads it as YAML, the GTM Engine page as JSON.
            from_pool = pc.from_pool if pc.campaign_type == "lead_pool" and pc.from_pool in pool_ids else ""
            (folder / "brief.yaml").write_text(json.dumps(
                {**brief.model_dump(), "planned_by": ACTOR, "risks": pc.risks,
                 "campaign_type": pc.campaign_type, "from_pool": from_pool,
                 "estimated_audience": pc.estimated_audience, "widen_options": pc.widen_options}, indent=2))
            self._put(slug, CampaignState(stage="planned"))
            self.state["last_planned_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            channel = setup.fit(pc.channels)
            if linkedin.plan_channels(self.store.dir, slug, channel):
                self.report.actions.append(f"{slug}: email and LinkedIn")
            if sequence.plan_default(self.store.dir, slug, channel, setup):
                self.report.actions.append(f"{slug}: outreach steps set to "
                                           f"'{sequence.TEMPLATES[sequence.DEFAULT_FOR_CHANNEL[channel]]}'")
            taken.add(slug)
            seeded = seed_from_pool(self.store.dir, from_pool, slug) if from_pool else 0
            pool_ids.discard(from_pool)            # one campaign per pool
            self.report.actions.append(f"planned campaign '{pc.name}' ({pc.campaign_type}"
                                       + (f", {seeded} people from a lead pool" if seeded else "") + ")")
            self._emit("campaign.planned", slug, priority=pc.priority, campaign_type=pc.campaign_type,
                       from_pool=from_pool, seeded=seeded)

    # ------------------------------------------------------------------ 5. advance
    def advance_all(self) -> None:
        from gtm.llm import is_out_of_credit
        for name in self.active():
            try:
                if self.no_ai:
                    self.advance_without_ai(name)
                    continue
                before = self._campaign(name)
                try:
                    self.advance(name)
                except Exception as exc:
                    if not is_out_of_credit(exc):
                        raise
                    self._out_of_credit("advance")
                    cs = self._campaign(name)          # a person's request the failed step took stays open
                    cs.pending_target = cs.pending_target or before.pending_target
                    cs.pending_copy = cs.pending_copy or before.pending_copy
                    self._put(name, cs)
                    self.advance_without_ai(name)
            except OutOfBudget:
                raise
            except (GateError, LaunchError, FileNotFoundError, ValueError) as exc:
                cs = self._campaign(name)
                cs.waiting_for = str(exc)[:300]
                self._put(name, cs)
                self.report.waiting.append(f"{name}: {cs.waiting_for}")

    def advance(self, name: str) -> None:
        """Move one campaign forward until it needs a person, a key, time, or more budget."""
        cs = self._campaign(name)
        cs.waiting_for = ""
        before = self._progress(name)
        since = self._run_cost()
        try:
            for _ in range(12):                    # bounded: each pass does at most one step
                self._check_budget()
                if self._over_campaign_budget(name, cs, since):
                    break
                seen = len(self.report.actions)
                step = self._next_step(name, cs)
                for line in self.report.actions[seen:]:
                    activity.note(line)
                self._put(name, cs)
                if step is None:
                    break
        finally:
            led = self._ledger()["campaigns"]
            led[name] = round(led.get(name, 0.0) + self._run_cost() - since, 4)
            cs.go = []                         # a go-ahead covers this run only
        if "list stopped growing" in cs.waiting_for and self._progress(name) == before:
            cs.runs_no_progress += 1
            if cs.runs_no_progress >= NO_PROGRESS_RUNS:
                self._stop(name, cs, f"no progress for {cs.runs_no_progress} runs: the search adds no one "
                                     "who fits; the strategist will re-plan the slice")
        else:
            cs.runs_no_progress = 0
        self._put(name, cs)
        if cs.waiting_for:
            self.report.waiting.append(f"{name}: {cs.waiting_for}")
            if cs.waiting_for.startswith("a person"):
                from gtm.chat import post
                title = (self.store.read_brief(name) or {}).get("name", name)
                post(self.store, "reviewer", f"{title} is waiting for you: {cs.waiting_for[len('a person'):].strip(' :')}.",
                     to="you", campaign=name, dedupe=True)

    def _wait(self, cs: CampaignState, reason: str) -> None:
        cs.waiting_for = reason

    def advance_without_ai(self, name: str) -> None:
        """The Anthropic account is out of credit: move a campaign on with the steps that need no AI. People
        already found get their emails looked up and checked (no new search, within the credit budget);
        people scored before, or kept by the client, are ready without the Qualifier; and outreach goes on
        only where its copy is already written and approved (and, for emails, each lead's first line already
        researched). Writing and reviewing the target and the copy, scoring and research wait, and are
        named in the report."""
        from gtm import agentspec, sequence
        from gtm.linkedin import edited_by_person, load_copy
        s, cfg = self.store, self.cfg
        cdir = s.dir / "campaigns" / name
        cs = self._campaign(name)
        cs.waiting_for = ""
        since = self._run_cost()
        try:
            self._check_budget()
            spec = agentspec.load(cdir)
            # --- the target
            if not s.versions("campaign_icp", name):
                self._ai_wait(name, "writing its target")
            elif not s.is_approved("campaign_icp", name):
                if cfg.auto_approve:
                    self._ai_wait(name, "reviewing its target")
                else:
                    self._wait(cs, "a person to approve the campaign target")
            elif cs.pending_target or (spec is not None and agentspec.state(cdir).get("icp_hash")
                                       not in (None, agentspec.icp_hash(spec))):
                self._ai_wait(name, "rewriting its target (the current one is used until then)")
            # --- people already found: emails looked up and checked
            leads = LeadStore(cdir)
            p = self.pipe.providers
            found = [x for x in leads.load() if x.status == "found" and not x.email]
            if found and p is not None and p.enrichers and self._may("list_builder", cs):
                self._set_deadline()
                r = self.pipe.enrich_found(name)
                if r.enriched or r.no_email or r.verified:
                    self.report.actions.append(f"{name}: emails looked up for people already found "
                                               f"({r.enriched} found, {r.verified} checked)")
                    if r.enriched:
                        agentspec.activity(cdir, "leads_enriched", f"{r.enriched} email"
                                           f"{'s' if r.enriched != 1 else ''} found for people already in the list",
                                           f"{r.verified} checked")
                if getattr(p, "companies", None) is not None:
                    unscored = sum(1 for x in leads.load() if x.status == "found" and x.fit_score is None)
                    if unscored:
                        self._ai_wait(name, f"scoring {unscored} people before their emails are looked up")
            elif found and (p is None or not p.enrichers):
                self._wait(cs, "an Apollo or Treg key to look up the emails of the people found")
            if s.is_approved("campaign_icp", name) and agentspec.sourcing_on(cdir) and not cs.stop_reason \
                    and not cs.retired:
                self._ai_wait(name, "finding and scoring new people")
            # --- people scored before (or kept by the client) need no Qualifier
            r = self.pipe.qualify(name, ai=False)
            if r.qualified:
                self.report.actions.append(f"{name}: {r.qualified} people scored before are ready")
            counts = leads.counts()
            if counts.get("verified"):
                self._ai_wait(name, f"scoring {counts['verified']} lead{'s' if counts['verified'] != 1 else ''}")
            # --- the copy: only what is written and approved goes out
            ready = False
            if sequence.needs_email_copy(cdir):
                if not s.versions("sequence", name):
                    self._ai_wait(name, "writing the emails")
                elif not s.is_approved("sequence", name):
                    if cfg.auto_approve:
                        self._ai_wait(name, "reviewing the emails")
                    else:
                        self._wait(cs, "a person to approve the emails")
                else:
                    if cs.pending_copy:
                        self._ai_wait(name, "rewriting the emails as asked (the approved ones are used until then)")
                    n = counts.get("qualified", 0)
                    if n and not cs.stop_reason:
                        self._ai_wait(name, f"researching and personalising {n} lead{'s' if n != 1 else ''}")
                    ready = bool(counts.get("researched"))
            else:
                copy = load_copy(cdir)
                if not copy:
                    self._ai_wait(name, "writing the LinkedIn messages")
                elif not copy.get("approved"):
                    if not cfg.auto_approve or edited_by_person(copy):
                        self._wait(cs, "a person to approve the LinkedIn messages")
                    else:
                        self._ai_wait(name, "approving the LinkedIn messages")
                else:
                    if cs.pending_copy:
                        self._ai_wait(name, "rewriting the LinkedIn messages as asked (the approved ones are used "
                                            "until then)")
                    ready = bool(counts.get("qualified") or counts.get("researched"))
            if ready:
                self._launch(name, cs)
        except (GateError, LaunchError, FileNotFoundError, ValueError) as exc:
            cs.waiting_for = str(exc)[:300]
        finally:
            led = self._ledger()["campaigns"]
            led[name] = round(led.get(name, 0.0) + self._run_cost() - since, 4)
            cs.go = []
        self._put(name, cs)
        if cs.waiting_for:
            self.report.waiting.append(f"{name}: {cs.waiting_for}")

    # ------------------------------------------------------------------ capacity (gtm/capacity.py)
    def _steps(self, name: str) -> int:
        if self.store.versions("sequence", name):
            seq = self.store.load("sequence", Sequence, campaign=name)
            return max(1, len(seq.variants[0].steps))
        return 4

    def _waiting_in_instantly(self, name: str, rec: dict) -> int:
        """People uploaded to Instantly who haven't had their first email yet."""
        cache = self.__dict__.setdefault("_waiting_cache", {})
        if name not in cache:
            sender, n = self._sender(), 0
            if sender is not None and rec.get("campaign_id"):
                try:
                    raw = sender.campaign_stats(rec["campaign_id"]).raw or {}
                    n = max(0, int(raw.get("leads_count") or 0) - int(raw.get("contacted_count") or 0))
                except Exception as exc:  # noqa: BLE001 - unknown means "assume none waiting"
                    log.warning("Could not read %s's waiting leads: %s", name, exc)
            cache[name] = n
        return cache[name]

    def capacity(self) -> dict:
        """What the client's inboxes can send, for the Strategist and the lead runway."""
        if "_capacity" in self.__dict__:
            return self.__dict__["_capacity"]
        out: dict = {}
        if self._sender() is not None:
            try:
                accounts = self._accounts()
                senders = self.cfg.sender_emails or (self._pick_senders() if self.cfg.auto_pick_senders else [])
                sends = daily_sends(accounts, senders or None)
                per_day = new_people_per_day(sends, 4)
                out = {"inboxes": len(senders) or sum(1 for a in accounts if a.active),
                       "emails_per_day": sends, "new_people_per_day": round(per_day),
                       "new_people_per_week": round(per_day * 5),
                       "people_for_one_test_round": 2 * self.cfg.test_sample_per_variant,
                       "max_campaigns": self.cfg.max_active_campaigns,
                       "runway_days": self.cfg.runway_days}
            except Exception as exc:  # noqa: BLE001
                log.warning("Could not read sending capacity: %s", exc)
        self.__dict__["_capacity"] = out
        return out

    def _runway(self, name: str, counts: dict) -> Runway | None:
        """How many days of sending this campaign has ready, and how many people to add. None when the
        inboxes can't be read (then the list grows in batches up to leads_per_campaign, as before)."""
        cap = self.capacity()
        if not cap.get("emails_per_day"):
            return None
        rec = LaunchRecord(self.store.dir / "campaigns" / name).load()
        sharing = max(1, len(self.active()))
        sends = rec.get("daily_total") or cap["emails_per_day"] / sharing
        return runway(per_day=new_people_per_day(sends, self._steps(name)),
                      qualified=counts.get("qualified", 0), researched=counts.get("researched", 0),
                      waiting=self._waiting_in_instantly(name, rec) if rec.get("campaign_id") else 0,
                      runway_days=self.cfg.runway_days, max_runway_days=self.cfg.max_runway_days)

    def _sync_brief_limits(self, name: str) -> None:
        """Briefs written under older, smaller lead-data limits take the current setting."""
        path = self.store.dir / "campaigns" / name / "brief.yaml"
        brief = self.store.read_brief(name)
        if int(brief.get("max_enrichment_credits") or 0) < self.cfg.max_enrichment_credits:
            path.write_text(json.dumps({**brief, "max_enrichment_credits": self.cfg.max_enrichment_credits},
                                       indent=2))

    def _widen(self, name: str, cs: CampaignState) -> bool | None:
        """Strategist: the search ran out before the runway was full. Widen the same campaign (same
        persona and offer) up to max_widen_rounds times; after that, it gives up its place."""
        if cs.widened >= self.cfg.max_widen_rounds:
            return self._list_complete(name, cs, f"the search ran out after widening {cs.widened} time(s)")
        if not self._may("strategist", cs):
            return self._hold("strategist", cs)
        activity.step("strategist", "Widening the campaign's search", name)
        self._check_budget()
        icp = self.store.load("campaign_icp", CampaignICP, campaign=name)
        brief = self.store.read_brief(name)
        source = getattr(getattr(self.pipe.providers, "source", None), "name", "")
        w = widen_search(self.pipe.llm, self.pipe.settings, self.store.load("brain", BusinessBrain), icp,
                         self.pipe._brief(name), funnel=funnel(self.store.dir / "campaigns" / name),
                         widen_options=brief.get("widen_options") or [], round_no=cs.widened + 1,
                         lead_source=source)
        cs.widened += 1
        if not w.same_persona_and_offer:
            return self._list_complete(name, cs, f"widening further would change who it's for ({w.what_changed})")
        v = self.store.save("campaign_icp", icp.model_copy(update={"search_filters": w.search_filters}), campaign=name)
        leads = LeadStore(self.store.dir / "campaigns" / name)
        leads.save_state({**leads.state(), "exhausted": False, "next_page": 1})
        self.report.actions.append(f"{name}: search widened (round {cs.widened}): {w.what_changed}; "
                                   f"campaign target v{v} goes to review")
        self._emit("campaign.widened", name, round=cs.widened, change=w.what_changed, version=v)
        return True

    def _list_complete(self, name: str, cs: CampaignState, why: str) -> None:
        """No more people to add: Instantly keeps sending, and the campaign gives up its place."""
        counts = LeadStore(self.store.dir / "campaigns" / name).counts()
        if not counts.get("uploaded"):
            cs.retired = True
            cs.stop_reason = cs.stop_reason or why
            return
        cs.filled_at = cs.filled_at or now()
        if not cs.list_done:
            cs.list_done = True
            cs.stop_reason = cs.stop_reason or (f"list complete: {counts['uploaded']} people uploaded; {why}; "
                                                "Instantly keeps sending the sequence")
            self.report.actions.append(f"{name}: list complete ({why}); its place goes to the next campaign")
        return

    def _progress(self, name: str) -> int:
        """Leads that got somewhere: checked emails and people who fit."""
        counts = LeadStore(self.store.dir / "campaigns" / name).counts()
        return sum(counts.get(k, 0) for k in ("verified", "qualified", "researched", "uploaded"))

    def _stop(self, name: str, cs: CampaignState, reason: str) -> None:
        """Stop adding leads. With nothing uploaded the campaign retires; with uploads its sequence
        keeps running and it frees its slot. Either way the strategist sees why, and plans again."""
        cs.stop_reason, cs.waiting_for = reason, ""
        counts = LeadStore(self.store.dir / "campaigns" / name).counts()
        uploaded = counts.get("uploaded", 0)
        if uploaded:
            cs.filled_at = cs.filled_at or now()
            cs.list_done = True
        elif counts.get("researched") and self.store.is_approved("sequence", name):
            pass                                   # researched leads still go out; then its list is done
        else:
            cs.retired = True
            cs.verdict = cs.verdict or f"stopped: {reason}"
        self.state["learnings"] = [*self.state.get("learnings", []), f"{name} stopped early: {reason}"][-30:]
        self.report.actions.append(f"{name}: stopped ({reason})")
        self._emit("campaign.stopped", name, reason=reason, uploaded=uploaded)
        from gtm.chat import post
        who = ("qualifier" if reason.startswith("segment check") else "researcher" if reason.startswith("research")
               else "guardian" if "spend" in reason or "cost" in reason else "analyst")
        title = (self.store.read_brief(name) or {}).get("name", name)
        post(self.store, who, f"Stopped adding people to {title}: {reason}. Please plan around it.",
             to="strategist", campaign=name, dedupe=True)

    def _next_step(self, name: str, cs: CampaignState):
        s, cfg = self.store, self.cfg
        from gtm import agentspec
        # --- campaign target (G1); an agent's comes from what the person chose in the wizard
        if agentspec.is_agent(s.dir / "campaigns" / name):
            if agentspec.ensure_icp(self, name, cs):
                return True
        elif not s.versions("campaign_icp", name):
            if not self._may("icp", cs):
                return self._hold("icp", cs)
            v = self.pipe.campaign_icp(name)
            cs.stage = "target_written"
            self.report.actions.append(f"{name}: campaign target v{v} written")
            return True
        elif cs.pending_target:                    # a person asked for a change in the team chat
            words, cs.pending_target = cs.pending_target, ""
            v = self.pipe.campaign_icp(name, feedback=f"From the team: {words}")
            cs.redos.pop("campaign_icp", None)
            self.report.actions.append(f"{name}: campaign target rewritten as v{v} from the team chat")
            return True
        if not s.is_approved("campaign_icp", name):
            return self._gate(name, cs, "campaign_icp")
        cdir = s.dir / "campaigns" / name
        sourcing = agentspec.sourcing_on(cdir)     # an agent's "sourcing" switch; always on for other campaigns
        src_more = agentspec.source_more(cdir)     # the person asked the agent for more leads
        # --- segment check: a small scored sample before any email is written or looked up
        if not cs.scouted and not sourcing and not LeadStore(cdir).load():
            self._wait(cs, agentspec.SOURCING_OFF)
            return None
        if not cs.scouted:
            if not self._may("list_builder", cs):
                return self._hold("list_builder", cs)
            return self._scout(name, cs)
        if cs.retired:
            return None
        leads = LeadStore(s.dir / "campaigns" / name)
        counts, state = leads.counts(), leads.state()
        pool = sum(counts.get(k, 0) for k in ("verified", "qualified", "researched", "uploaded"))
        # Searching stops when the source runs out, but people already found may still need emails.
        more = not state.get("exhausted") or counts.get("found", 0) > 0
        rw = self._runway(name, counts)            # None: inboxes unknown; grow in batches as before
        short = rw is None or rw.need > 0 or src_more
        can_grow = (pool < cfg.leads_per_campaign or src_more) and more and not cs.stop_reason and short \
            and sourcing
        if counts.get("verified") and not cs.stop_reason:
            if not self._may("qualifier", cs):
                return self._hold("qualifier", cs)
            r = self.pipe.qualify(name)
            cs.stage = "qualifying"
            self.report.actions.append(f"{name}: qualified {r.qualified} of {r.assessed} leads")
            return True if r.assessed else None
        # --- emails (G2): written once enough people fit, so no copy is paid for an empty segment
        ready = counts.get("researched", 0) + counts.get("uploaded", 0) + \
            (0 if cs.stop_reason else counts.get("qualified", 0))
        from gtm import sequence
        email_copy = sequence.needs_email_copy(s.dir / "campaigns" / name)   # a LinkedIn-only tree needs no emails
        li_copy = None if email_copy else sequence.linkedin_copy_step(self, name, cs, ready, can_grow)
        if not email_copy and li_copy not in (sequence.READY, sequence.LATER):
            return li_copy
        if email_copy and cs.pending_copy and s.versions("sequence", name):    # a person asked in the team chat
            words, cs.pending_copy = cs.pending_copy, ""
            r = self.pipe.write_copy(name, feedback=f"From the team: {words}")
            cs.redos.pop("sequence", None)
            self.report.actions.append(f"{name}: emails rewritten as v{r.sequence_version} from the team chat")
            return True
        if email_copy and not s.versions("sequence", name):
            if ready >= MIN_READY_FOR_COPY or (ready and not can_grow):
                if not self._may("copywriter", cs):
                    return self._hold("copywriter", cs)
                words, cs.pending_copy = cs.pending_copy, ""
                r = self.pipe.write_copy(name, feedback=f"From the team: {words}" if words else "")
                cs.stage = "emails_written"
                self.report.actions.append(f"{name}: emails v{r.sequence_version} written for {ready} people "
                                           f"who fit ({'passed' if r.verdict.passed else 'did not pass'} "
                                           "the critic)")
                return True
        elif email_copy and not s.is_approved("sequence", name):
            return self._gate(name, cs, "sequence")
        elif email_copy or li_copy == sequence.READY:
            # Research only what the next research_runway_days of sending needs: research ages, and costs.
            upload_ready = counts.get("researched", 0) + (
                self._waiting_in_instantly(name, LaunchRecord(s.dir / "campaigns" / name).load()) if rw else 0)
            room = research_room(rw, upload_ready, cfg)
            if email_copy and counts.get("qualified") and not cs.stop_reason and room > 0:
                if not self._may("researcher", cs):
                    return self._hold("researcher", cs)
                r = self.pipe.research(name, max_accounts=min(cfg.research_accounts_per_run, room),
                                       stop_share=RESEARCH_STOP_SHARE)
                cs.stage = "researching"
                self.report.actions.append(f"{name}: researched {r.accounts} companies for {r.leads} leads"
                                           + (f", left out {r.excluded} the research ruled out" if r.excluded else ""))
                if r.stopped_early:
                    self._stop(name, cs, r.stopped_early)
                    return True
                return True if r.leads else None
            if counts.get("researched") or (not email_copy and counts.get("qualified")):
                return self._launch(name, cs)
        f = funnel(s.dir / "campaigns" / name)
        if not cs.stop_reason and f["scored"] >= LOW_YIELD_SCORED and f["fit"] / f["scored"] < LOW_YIELD_RATE:
            self._stop(name, cs, f"low yield: {f['fit']} of {f['scored']} scored people fit "
                                 f"({f['fit'] / f['scored']:.0%}); the strategist will re-plan the slice")
            return True if counts.get("uploaded") else None
        finish_found = not sourcing and counts.get("found", 0) > 0 and not cs.stop_reason
        if can_grow or finish_found:               # sourcing off: only the people already found get emails
            if self.pipe.providers is None or self.pipe.providers.source is None:
                self._wait(cs, "an Apollo or Treg API key on the GTM Engine page to build the lead list")
                return None
            if self.pipe.providers.verifier is None and sequence.needs_email(s.dir / "campaigns" / name) \
                    and not any(getattr(e, "name", "") == "treg" for e in self.pipe.providers.enrichers or []):
                self._wait(cs, "an email checker: connect Instantly, or ask the Layveo team to turn on email "
                               "checks, so new emails can be verified before they are sent")
                return None
            if not self._may("list_builder", cs):
                return self._hold("list_builder", cs)
            self._set_deadline()
            self._sync_brief_limits(name)
            r = self.pipe.build_list(name, max(1, min(cfg.list_batch, cfg.leads_per_campaign - pool))
                                     if not src_more else cfg.list_batch, **({} if sourcing else {"search": False}))
            agentspec.sourced(cdir, r.added)
            if r.added:
                agentspec.activity(cdir, "leads_found", f"{r.added} new lead{'s' if r.added != 1 else ''} found",
                                   f"{r.verified} with a checked email", count=r.added)
            cs.stage = "building_list"
            self.report.actions.append(f"{name}: list +{r.added} found, {r.verified} verified")
            if r.verified == 0 and not sourcing:
                self._wait(cs, agentspec.SOURCING_OFF)
                return None
            if r.verified == 0 and (r.exhausted or r.added == 0 or r.credits_spent == 0 or r.credits_left <= 0):
                self._wait(cs, "more enrichment credits or wider targeting: the list stopped growing")
                return None
            return True
        ran_out = not cs.stop_reason and short and (not more or pool >= cfg.leads_per_campaign) and sourcing
        if counts.get("uploaded"):
            if LaunchRecord(s.dir / "campaigns" / name).load().get("status") == "active":
                cs.stage = "live"
                if ran_out and pool < cfg.leads_per_campaign:
                    return self._widen(name, cs)   # same persona and offer, wider search, before a new campaign
                if ran_out:
                    return self._list_complete(name, cs, f"it reached its {cfg.leads_per_campaign}-person ceiling")
                if rw is not None and not cs.list_done:
                    cs.waiting_for = ""
                    cs.stage = f"live: {rw.summary()}"[:120]
                return None
            return self._launch(name, cs)
        if ran_out and cs.scouted and cs.widened < cfg.max_widen_rounds and not state.get("scout_only"):
            return self._widen(name, cs)
        if not sourcing:                           # an agent whose sourcing the person turned off
            self._wait(cs, agentspec.SOURCING_OFF)
            return None
        self._wait(cs, "no leads left to add: the search is exhausted; the strategist will plan a new slice")
        cs.retired = (state.get("exhausted", False) or bool(cs.stop_reason)) and not counts.get("uploaded")
        if cs.retired:
            cs.stop_reason = cs.stop_reason or "search ran out with no one to upload"
        return None

    def _scout(self, name: str, cs: CampaignState):
        """Segment check: find and score a small sample before writing emails or paying for email
        lookups. Too few fit: the campaign stops and the strategist plans another segment."""
        leads = LeadStore(self.store.dir / "campaigns" / name)
        if leads.load():                           # a lead-pool campaign, or one from before the check
            cs.scouted = True
            return True
        if self.pipe.providers is None or self.pipe.providers.source is None:
            self._wait(cs, "an Apollo or Treg API key on the GTM Engine page to check the segment")
            return None
        self._set_deadline()
        r = self.pipe.build_list(name, SCOUT_SAMPLE, scout=True)
        if r.added:
            from gtm.agentspec import activity as feed
            feed(leads.dir, "leads_found", f"{r.added} people found for the segment check", count=r.added)
        found = leads.load()
        checked = [x for x in found if x.fit_score is not None
                   or (x.status == "rejected" and x.reject_reason.startswith(("disqualified", "fit score")))]
        fit = [x for x in found if x.status != "rejected" and x.fit_score is not None]
        n, k = len(checked), len(fit)
        rate = k / n if n else 0.0
        summary = f"{k} of {n} sampled people fit ({rate:.0%})"
        if n == 0 and r.added == 0:
            problem = "the search found no one for this target"
        elif n < SCOUT_MIN_CHECKED:
            enough = k >= min(MIN_READY_FOR_COPY, self.cfg.leads_per_campaign)   # small, but fills the list
            problem = "" if (k and (enough or not r.exhausted)) else f"only {r.added} people match the search"
        else:
            problem = "" if rate >= SCOUT_MIN_FIT_RATE else f"under {SCOUT_MIN_FIT_RATE:.0%} fit"
        cs.scout = summary
        if problem:
            today = datetime.now(timezone.utc).date().isoformat()
            self.state["scout_failures"] = [*self.state.get("scout_failures", []), today][-30:]
            self._stop(name, cs, f"segment check: {summary}; {problem}, so no emails were written")
            self._emit("campaign.scouted", name, passed=False, checked=n, fit=k)
            return None
        cs.scouted, cs.stage = True, "segment_checked"
        self.report.actions.append(f"{name}: segment check passed, {summary}")
        self._emit("campaign.scouted", name, passed=True, checked=n, fit=k)
        return True

    def _launch(self, name: str, cs: CampaignState):
        cfg = self.cfg
        told = "operator" in cs.go
        from gtm import agentspec
        cdir = self.store.dir / "campaigns" / name
        if agentspec.paused(cdir):                 # an agent the person paused: everything is ready, nothing goes
            self._wait(cs, agentspec.PAUSED_WAIT)
            return None
        if not self._may("operator", cs):
            return self._hold("operator", cs)
        from gtm import sequence
        from gtm.linkedin import email_enabled
        tree = sequence.load(self.store.dir / "campaigns" / name)    # an outreach tree runs in gtm/sequence.py
        if tree is not None and not sequence.uses_email(tree):
            return sequence.launch(self, name, cs)
        if tree is None and not email_enabled(self.store.dir / "campaigns" / name):   # LinkedIn only (channels.json)
            cs.stage = "linkedin_only"
            sequence.linkedin_only_started(self, name)
            return None
        if self._sender() is None:
            self._wait(cs, "an email account: add one (or connect Instantly or Smartlead) in Settings → Integrations")
            return None
        if not self.pipe._brief(name).sender_emails:
            picked = self._pick_senders() if cfg.auto_pick_senders else []
            if not picked:
                self._wait(cs, "sending inboxes: no active, warmed Instantly inbox matches "
                               f"'{self._sender_match()}'; add inboxes in the autopilot settings")
                return None
            path = self.store.dir / "campaigns" / name / "brief.yaml"
            path.write_text(json.dumps({**self.store.read_brief(name), "sender_emails": picked}, indent=2))
            self.report.actions.append(f"{name}: picked {len(picked)} healthy Instantly inboxes to send from")
            self._emit("senders.picked", name, senders=picked)
        rec = LaunchRecord(self.store.dir / "campaigns" / name).load()
        if rec.get("paused_reason"):               # the Guardian paused it: only a person restarts it
            self._wait(cs, "a person to check this campaign: the Guardian paused it")
            return None
        if tree is not None:
            return sequence.launch(self, name, cs)
        gate = agentspec.ContactGate(cdir)
        if gate.check:                             # check_each_lead: only leads a person approved go out
            leads = LeadStore(cdir).load()
            if not any(x.status == "researched" and gate.allows(x) for x in leads) \
                    and not any(x.status == "uploaded" for x in leads):
                self._wait(cs, "a person to check the new leads before anyone is contacted")
                return None
        if not rec.get("campaign_id"):             # first launch, our own sender: placement test (warns only)
            from gtm.placement import before_launch
            try:
                before_launch(self)
            except Exception as exc:  # noqa: BLE001 - a test that cannot run never blocks a launch
                log.warning("Placement test before launch failed: %s", exc)
        r = self.pipe.launch(name, activate=(cfg.auto_activate or told) and rec.get("status") != "active")
        live = r.activated or rec.get("status") == "active"
        cs.stage = "live" if live else "launched_paused"
        if r.uploaded or r.activated:
            self.report.actions.append(f"{name}: uploaded {r.uploaded} leads to Instantly"
                                       + (" and started sending" if r.activated else ""))
        if r.plan:
            self.report.actions.append(f"{name}: {r.plan}")
        if not live:
            self._wait(cs, "a person to tell @Operator to start sending in the chat (it asks before sending)")
        return None

    def _sender_match(self) -> str:
        if self.cfg.sender_match.strip():
            return self.cfg.sender_match.strip().lower()
        site = self.store.load("brain", BusinessBrain).website
        return website_domain(site).split(".")[0]

    def _pick_senders(self) -> list[str]:
        """Active inboxes with a healthy warmup whose domain contains the match text. The client's
        main website domain is never used for cold email."""
        match, own = self._sender_match(), website_domain(self.store.load("brain", BusinessBrain).website)
        if not match:
            return []
        min_score = self.pipe.settings.caps.min_warmup_score
        good = [a for a in self._sender().list_accounts()
                if a.active and (a.warmup_score is None or a.warmup_score >= min_score) and "@" in a.email
                and match in a.email.split("@")[1] and a.email.split("@")[1] != own]
        good.sort(key=lambda a: (a.warmup_score is None, -(a.warmup_score or 0), a.email))
        return [a.email for a in good[:self.cfg.max_senders]]

    # ------------------------------------------------------------------ approvals
    def _gate(self, name: str, cs: CampaignState, doc: str):
        activity.step("reviewer", f"Reviewing the {'campaign target' if doc == 'campaign_icp' else 'emails'}", name)
        if not self.cfg.auto_approve:
            self._wait(cs, f"a person to approve the {'campaign target' if doc == 'campaign_icp' else 'emails'}")
            return None
        reasons, notes, confidence = self._review(name, doc)
        label = "campaign target" if doc == "campaign_icp" else "emails"
        if not reasons and confidence >= self.cfg.min_reviewer_confidence:
            v = self.store.approve(doc, by=ACTOR, campaign=name)
            cs.stage = "target_approved" if doc == "campaign_icp" else "emails_approved"
            self.report.actions.append(f"{name}: autopilot approved the {label} v{v}")
            self._emit("doc.auto_approved", name, doc=doc, version=v, notes=notes)
            return True
        redos = cs.redos.get(doc, 0)
        feedback = "; ".join(reasons) or "the reviewer was not confident enough: " + "; ".join(notes)
        self._emit("doc.auto_rejected", name, doc=doc, reasons=reasons, confidence=confidence, redo=redos)
        if redos >= self.cfg.max_redos:
            self._wait(cs, f"a person to review the {label} (autopilot rejected it: {feedback[:200]})")
            return None
        cs.redos[doc] = redos + 1
        from gtm import agentspec
        if doc == "campaign_icp" and agentspec.is_agent(self.store.dir / "campaigns" / name):
            agentspec.ensure_icp(self, name, cs, feedback=feedback)   # back to the person's filters, fixed
        elif doc == "campaign_icp":
            v = self.pipe.campaign_icp(name, feedback=feedback)
            self.report.actions.append(f"{name}: campaign target rewritten as v{v} after review")
        else:
            r = self.pipe.write_copy(name, feedback=feedback)
            self.report.actions.append(f"{name}: emails rewritten as v{r.sequence_version} after review")
        return True

    def _review(self, name: str, doc: str) -> tuple[list[str], list[str], int]:
        s, settings = self.store, self.pipe.settings
        brain = s.load("brain", BusinessBrain)
        gicp = s.load("general_icp", GeneralICP)
        brief = self.pipe._brief(name)
        cicp = s.load("campaign_icp", CampaignICP, campaign=name)
        reasons = code_checks_icp(cicp, brain) if doc == "campaign_icp" else []
        context: dict = {"business_brain": brain, "general_icp": gicp, "campaign_brief": brief}
        if doc == "sequence":
            seq = s.load("sequence", Sequence, campaign=name)
            critique = s.load("critique", Critique, campaign=name) if s.versions("critique", name) else None
            if critique is None or not judge(critique, settings).passed:
                why = judge(critique, settings).reasons if critique else ["no critique saved"]
                return ["the Copy Critic did not pass the emails: " + "; ".join(why)], [], 5
            context["campaign_icp"] = cicp
            document = seq
        else:
            document = cicp
        if reasons:                               # no model call when the code already says no
            return reasons, [], 5
        self._check_budget()
        r = review(self.pipe.llm, settings, kind=doc, document=document, context=context)
        return ([] if r.approve else (r.blocking_reasons or ["the reviewer did not approve"])), r.notes, r.confidence


def sequence_days(seq: Sequence) -> int:
    """Days from a person's first email to their last (each step's offset counts from the one before)."""
    return sum(s.day_offset for s in seq.variants[0].steps) if seq.variants else 0


def website_domain(url: str) -> str:
    host = url.lower().split("://")[-1].split("/")[0].split(":")[0]
    return host[4:] if host.startswith("www.") else host


def code_checks_icp(icp: CampaignICP, brain: BusinessBrain) -> list[str]:
    problems = []
    total = sum(c.weight for c in icp.scoring)
    if icp.scoring and total != 100:
        problems.append(f"scoring weights sum to {total}, not 100")
    if not icp.scoring:
        problems.append("no scoring criteria")
    if not (icp.search_filters.person_titles or icp.persona_titles):
        problems.append("no job titles to search for")
    if not icp.search_filters.locations:
        problems.append("no locations in the search filters")
    known = {p.id for p in brain.proof_points}
    unknown = [pid for pid in icp.proof_ids_to_use if pid not in known]
    if unknown:
        problems.append(f"proof ids not in the business profile: {', '.join(unknown)}")
    return problems


def status_summary(store: ClientStore) -> dict:
    path = store.dir / "autopilot" / "status.json"
    return json.loads(path.read_text()) if path.exists() else {}
