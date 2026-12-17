"""Outreach trees: runs campaigns/<c>/sequence.json lead by lead across LinkedIn and email.

The app writes the tree (the visual builder); the engine runs it once per autopilot run (safe to run more
often) and keeps each lead's place in campaigns/<c>/sequence_state.json:

    {lead_email: {node, entered_at, since, waiting_until?, history: [{node, type, at, result, action?}],
                  done, stop_reason}}

Nodes: linkedin_visit, linkedin_follow, linkedin_like_post, linkedin_invite {note}, linkedin_message {copy},
email {step}, wait {days: business days in the lead's time zone}, condition {check: linkedin_accepted |
replied | has_email | has_linkedin | invite_pending, within_days?, yes, no}, end. next/yes/no null = end.

- A lead enters at `start` once the campaign's outreach has started (the Campaign Operator, gtm/autopilot.py)
  and the lead is ready: researched (or, in a LinkedIn-only tree, qualified). Entering moves it to
  "uploaded", so the list, the runway and the slot logic treat it as out of the door.
- Nodes run in order until a wait, a check still waiting for its answer, or a LinkedIn action stops the lead
  for this run. LinkedIn actions then run per account, inside the account's working hours and daily caps
  (invites and messages as in gtm/linkedin.py; visits 40, follows 20 and likes 20 a day at most), with
  random gaps; LinkedIn pushing back pauses the account (gtm/linkedin.py does the bookkeeping).
- Email nodes: with the Layveo sender, exactly that email is made due for the lead (NativeSender.send_step);
  with Instantly or Smartlead, the first email node adds the lead to the platform's campaign, which then
  sends every email itself, and later email nodes are recorded as "handled by <platform>".
- Any reply on any channel, an unsubscribe or "not interested", or the account owner writing to them by hand
  ends the lead's path. Replies are read from replies.jsonl (email and LinkedIn), acceptances from
  linkedin_state.json, which the LinkedIn step keeps current for every tracked campaign.

Without sequence.json nothing here runs and the campaign works exactly as before (channels.json).
"""

from __future__ import annotations

import json
import logging
import os
import random
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from gtm.leads import Lead, LeadStore, contact_key, now, remember_images

log = logging.getLogger(__name__)
UTC = timezone.utc

VERSION = 1
MAX_NODES = 30
MAX_HOPS = 40                      # nodes one lead may pass in one run (a tree has at most 30)
MAX_LI_ERRORS = 3                  # failed tries of one LinkedIn step before the lead moves on
HISTORY_KEEP = 80
LINKEDIN_TYPES = ("linkedin_visit", "linkedin_follow", "linkedin_like_post", "linkedin_invite", "linkedin_message")
NODE_TYPES = (*LINKEDIN_TYPES, "email", "wait", "condition", "end")
CHECKS = ("linkedin_accepted", "replied", "has_email", "has_linkedin", "invite_pending")
WINDOW_CHECKS = ("linkedin_accepted", "replied")
KIND = {"linkedin_visit": "visit", "linkedin_follow": "follow", "linkedin_like_post": "like",
        "linkedin_invite": "invite", "linkedin_message": "message"}
CONNECTED = ("accepted", "messaged", "followed_up")
# LinkedIn-side stops (linkedin_state.json) that end the whole path; others (no profile, invitation not
# accepted) only end the LinkedIn steps.
PATH_STOPS = {"replied": "replied", "owner_wrote": "the account owner is writing to them by hand",
              "unsubscribed or not interested": "unsubscribed or not interested",
              "lead no longer in the list": "no longer in the list",
              "already a connection": "already a LinkedIn connection (skip my connections is on)"}
TEMPLATES = {
    "linkedin_only": "LinkedIn only: invite → message → follow-up",
    "linkedin_then_email": "LinkedIn first, email if not accepted",
    "email_then_linkedin": "Email first, LinkedIn if no reply",
    "warm_up": "Warm-up touch: visit → follow → like → invite → message",
}
# The tree the Strategist starts a new campaign with, per planned channel (the app may change it).
DEFAULT_FOR_CHANNEL = {"linkedin": "linkedin_only", "email+linkedin": "email_then_linkedin"}
DEFAULT_EMAILS = 3                 # the Copywriter writes 3-4 emails; the tree is redrawn once they exist


# --------------------------------------------------------------------------- files
def _load(path: Path, default):
    try:
        return json.loads(path.read_text()) if path.exists() else default
    except ValueError:
        log.warning("Ignoring unreadable %s", path)
        return default


def _save(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    os.replace(tmp, path)


def _at(value) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def _iso(t: datetime) -> str:
    return t.astimezone(UTC).isoformat(timespec="seconds")


def path_of(campaign_dir: Path) -> Path:
    return Path(campaign_dir) / "sequence.json"


def present(campaign_dir: Path) -> bool:
    """The campaign has an outreach tree: it runs here, not through channels.json."""
    return path_of(campaign_dir).exists()


# --------------------------------------------------------------------------- reading and checking a tree
def children(node: dict) -> list:
    if node.get("type") == "condition":
        return [node.get("yes"), node.get("no")]
    if node.get("type") == "end":
        return []
    return [node.get("next")]


def reachable(seq: dict) -> list[str]:
    nodes, out, seen = seq.get("nodes") or {}, [], set()
    stack = [seq.get("start")] if seq.get("start") else []
    while stack:
        nid = stack.pop()
        if nid in seen or nid not in nodes:
            continue
        seen.add(nid)
        out.append(nid)
        stack.extend(reversed([k for k in children(nodes[nid]) if k]))
    return out


def problems(seq) -> list[str]:
    """What stops the tree from running, in plain words (empty when it can run)."""
    if not isinstance(seq, dict) or not isinstance(seq.get("nodes"), dict):
        return ["the outreach steps could not be read"]
    nodes, start = seq["nodes"], seq.get("start")
    if not start or start not in nodes:
        return ["the outreach steps have no first step"]
    out = []
    for nid, n in nodes.items():
        if not isinstance(n, dict) or n.get("type") not in NODE_TYPES:
            out.append(f"step {nid} has an unknown type")
            continue
        if any(k and k not in nodes for k in children(n)):
            out.append(f"step {nid} points to a step that does not exist")
        if n["type"] == "condition" and n.get("check") not in CHECKS:
            out.append(f"step {nid} checks something unknown")
    if len(reachable(seq)) > MAX_NODES:
        out.append(f"there are more than {MAX_NODES} steps")
    colour: dict[str, int] = {}

    def loops(nid: str) -> bool:                    # depth-first, a grey node seen again is a loop
        if nid not in nodes or not isinstance(nodes[nid], dict):
            return False
        if colour.get(nid) == 1:
            return True
        if colour.get(nid) == 2:
            return False
        colour[nid] = 1
        found = any(loops(k) for k in children(nodes[nid]) if k)
        colour[nid] = 2
        return found
    if loops(start):
        out.append("the steps go round in a loop")
    return out


def load(campaign_dir: Path) -> dict | None:
    """The tree, or None when the campaign has none."""
    if not present(campaign_dir):
        return None
    seq = _load(path_of(campaign_dir), None)
    return seq if isinstance(seq, dict) else {}


def _live_nodes(seq: dict | None) -> list[dict]:
    return [seq["nodes"][i] for i in reachable(seq)] if seq and isinstance(seq.get("nodes"), dict) else []


def uses_email(seq: dict | None) -> bool:
    return any(n.get("type") == "email" for n in _live_nodes(seq))


def uses_linkedin(seq: dict | None) -> bool:
    return any(n.get("type") in LINKEDIN_TYPES for n in _live_nodes(seq))


def email_steps_used(seq: dict | None) -> int:
    """The highest email step the tree sends (0: none)."""
    return max([int(n.get("step") or 1) for n in _live_nodes(seq) if n.get("type") == "email"], default=0)


def copy_keys(seq: dict | None) -> list[str]:
    """LinkedIn copy keys the tree uses: the invite note (when an invite has one) and the messages."""
    keys = set()
    for n in _live_nodes(seq):
        if n.get("type") == "linkedin_invite" and n.get("note"):
            keys.add(str(n["note"]))
        if n.get("type") == "linkedin_message" and n.get("voice") != "personalized" and n.get("copy"):
            keys.add(str(n["copy"]))

    def order(k: str):
        if k == "invite_note":
            return (0, 0, k)
        if k.startswith("message_") and k[8:].isdigit():
            return (1, int(k[8:]), k)
        return (2, 0, k)
    return sorted(keys, key=order)


def personal_email_steps(seq: dict | None) -> list[int]:
    """Email steps the tree writes per lead, in order."""
    steps = []
    for n in _live_nodes(seq):
        if n.get("type") == "email" and n.get("voice") == "personalized":
            steps.append(int(n.get("step") or 1))
    return steps


def uses_shared_email(seq: dict | None) -> bool:
    """An email step that sends the campaign's shared copy. A missing tree keeps today's rule."""
    if seq is None:
        return True
    return any(n.get("type") == "email" and n.get("voice") != "personalized" for n in _live_nodes(seq))


def needs_email(campaign_dir: Path) -> bool:
    """Whether leads need an email address. A LinkedIn-only tree does not."""
    seq = load(campaign_dir)
    return True if seq is None else uses_email(seq)


def needs_email_copy(campaign_dir: Path) -> bool:
    """Whether the campaign needs approved shared emails before it can start. A tree whose email
    steps are all written per lead does not. Campaigns without a tree keep today's rules."""
    seq = load(campaign_dir)
    return True if seq is None else uses_shared_email(seq)


# --------------------------------------------------------------------------- templates (same as the app's)
def _build(spec: list, template: str = "") -> dict:
    nodes: dict[str, dict] = {}
    counter = [0]

    def chain(items: list):
        first, prev = None, None
        for item in items:
            counter[0] += 1
            nid = f"n{counter[0]}"
            if prev is not None:
                prev["next"] = nid
            else:
                first = nid
            if "check" in item and "type" not in item:
                node = {"type": "condition", "check": item["check"],
                        **({"within_days": item.get("within_days", 7)} if item["check"] in WINDOW_CHECKS else {}),
                        "yes": None, "no": None}
                nodes[nid] = node
                node["yes"] = chain(item["yes"])
                node["no"] = chain(item["no"])
                return first
            node = {**item, "next": None}
            nodes[nid] = node
            prev = node
        return first
    start = chain(spec)
    return {"version": VERSION, **({"template": template} if template else {}), "start": start, "nodes": nodes}


def _emails(first: int, last: int, gap: int) -> list:
    out: list = []
    for i in range(first, last + 1):
        if i > first:
            out.append({"type": "wait", "days": gap})
        out.append({"type": "email", "step": i})
    return out


def template(tid: str, email_steps: int, external: bool = False) -> dict:
    """A ready-made tree; `external`: Instantly/Smartlead send the follow-ups, so one email step is enough."""
    k = max(1, min(email_steps or 1, 5))
    last = 1 if external else k
    tail = [{"type": "linkedin_message", "copy": "message_1"}, {"type": "wait", "days": 4},
            {"type": "linkedin_message", "copy": "message_2"}]
    visit, invite = {"type": "linkedin_visit"}, {"type": "linkedin_invite", "note": "invite_note"}
    if tid == "linkedin_only":
        spec = [visit, invite, {"check": "linkedin_accepted", "within_days": 14,
                                "yes": [{"type": "wait", "days": 1}, *tail], "no": []}]
    elif tid == "linkedin_then_email":
        spec = [visit, invite, {"check": "linkedin_accepted", "within_days": 7,
                                "yes": [{"type": "linkedin_message", "copy": "message_1"}, {"type": "wait", "days": 3},
                                        {"type": "linkedin_message", "copy": "message_2"}],
                                "no": _emails(1, last, 3)}]
    elif tid == "email_then_linkedin":
        spec = [*_emails(1, last, 3), {"type": "wait", "days": 2},
                {"check": "replied", "within_days": 10 if external else 3, "yes": [],
                 "no": [visit, invite, {"check": "linkedin_accepted", "within_days": 7, "yes": tail, "no": []}]}]
    elif tid == "warm_up":
        spec = [visit, {"type": "linkedin_follow"}, {"type": "wait", "days": 1}, {"type": "linkedin_like_post"},
                {"type": "wait", "days": 1}, invite,
                {"check": "linkedin_accepted", "within_days": 7, "yes": tail, "no": []}]
    else:
        raise ValueError(f"unknown template {tid}")
    return _build(spec, tid)


def plan_default(client_dir: Path, campaign: str, channel: str, setup) -> str:
    """A new campaign the Strategist planned: write the default tree for its channel, only when the app has
    not written one. Keeps channels.json in step for the older paths. Returns the template used, or ''."""
    tid = DEFAULT_FOR_CHANNEL.get(channel)
    cdir = Path(client_dir) / "campaigns" / campaign
    if not tid or present(cdir):
        return ""
    seq = template(tid, DEFAULT_EMAILS, external=bool(getattr(setup, "external_sender", False)))
    seq.update(written_by="engine", email_steps=DEFAULT_EMAILS,
               external=bool(getattr(setup, "external_sender", False)))
    _save(path_of(cdir), seq)
    ch_path = cdir / "channels.json"
    if not ch_path.exists():
        from gtm.linkedin import CHANNEL_DEFAULTS
        _save(ch_path, {"email": {"enabled": uses_email(seq)},
                        "linkedin": {**CHANNEL_DEFAULTS["linkedin"], "enabled": uses_linkedin(seq)}})
    return tid


def refresh_default(campaign_dir: Path, email_steps: int) -> bool:
    """The engine's own default tree, still untouched, takes the real number of emails once they exist."""
    seq = load(campaign_dir)
    if not seq or seq.get("written_by") != "engine" or not seq.get("template") or not email_steps:
        return False
    old, ext = int(seq.get("email_steps") or 0), bool(seq.get("external"))
    want = max(1, min(email_steps, 5))
    if old == want or seq.get("template") not in TEMPLATES:
        return False
    if template(seq["template"], old, ext)["nodes"] != seq.get("nodes"):
        return False                                   # someone changed it: theirs now
    new = template(seq["template"], want, ext)
    new.update(written_by="engine", email_steps=want, external=ext)
    _save(path_of(campaign_dir), new)
    return True


# --------------------------------------------------------------------------- time
def add_business_days(t: datetime, days: int, tz: str) -> datetime:
    """`days` working days (Monday to Friday) after `t`, at the same local time in `tz`."""
    try:
        zone = ZoneInfo(tz)
    except Exception:  # noqa: BLE001 - an unknown zone counts in UTC
        zone = ZoneInfo("UTC")
    local = t.astimezone(zone)
    left = max(0, int(days))
    while left > 0:
        local += timedelta(days=1)
        if local.weekday() < 5:
            left -= 1
    return local.astimezone(UTC)


# --------------------------------------------------------------------------- LinkedIn-only copy (advance)
READY, LATER = "ready", "later"


def linkedin_copy_step(ap, name: str, cs, ready: int, can_grow: bool):
    """A LinkedIn-only tree needs approved LinkedIn copy, not emails: write it once enough people fit,
    then approve it like the emails (code checks, autopilot reviewer on auto) or wait for a person.
    Returns READY (go on to launch), LATER (not enough people yet) or a step result (True / None)."""
    from gtm.autopilot import MIN_READY_FOR_COPY
    from gtm.linkedin import load_copy
    cdir = ap.store.dir / "campaigns" / name
    copy = load_copy(cdir)
    if copy.get("approved") and not cs.pending_copy:
        return READY
    if not copy or cs.pending_copy:
        if not cs.pending_copy and not (ready >= MIN_READY_FOR_COPY or (ready and not can_grow)):
            return LATER
        if not ap._may("copywriter", cs):
            return ap._hold("copywriter", cs)
        words, cs.pending_copy = cs.pending_copy, ""
        ap._check_budget()
        ap.pipe.write_linkedin_copy(name, feedback=f"From the team: {words}" if words else "")
        cs.stage = "linkedin_copy_written"
        ap.report.actions.append(f"{name}: LinkedIn messages written")
        return True
    return _approve_linkedin(ap, name, cs, copy)


def _approve_linkedin(ap, name: str, cs, copy: dict):
    from gtm.checks import check_linkedin
    from gtm.linkedin import _save as save_json
    from gtm.schemas import BusinessBrain
    cdir = ap.store.dir / "campaigns" / name
    from gtm.linkedin import edited_by_person
    if not ap.cfg.auto_approve or edited_by_person(copy):
        ap._wait(cs, "a person to approve the LinkedIn messages")
        return None
    blocking = [i for i in check_linkedin(copy_model(copy), brain=ap.store.load("brain", BusinessBrain))
                if i.severity == "block"]
    if not blocking:
        copy.update(approved=True, approved_by="autopilot", approved_at=now())
        save_json(cdir / "linkedin_copy.json", copy)
        cs.stage = "linkedin_copy_approved"
        ap.report.actions.append(f"{name}: autopilot approved the LinkedIn messages")
        return True
    redos = cs.redos.get("linkedin_copy", 0)
    if redos >= ap.cfg.max_redos:
        ap._wait(cs, f"a person to review the LinkedIn messages ({blocking[0].detail[:160]})")
        return None
    cs.redos["linkedin_copy"] = redos + 1
    ap._check_budget()
    ap.pipe.write_linkedin_copy(name, feedback="; ".join(i.detail for i in blocking))
    ap.report.actions.append(f"{name}: LinkedIn messages rewritten after the checks")
    return True


def copy_model(copy: dict):
    """linkedin_copy.json as the Copywriter's model (message_3 and later in extra_messages)."""
    from gtm.schemas import LinkedInCopy
    extra = [copy[k] for k in copy_message_keys(copy) if k not in ("message_1", "message_2")]
    return LinkedInCopy(invite_note=copy.get("invite_note", ""), message_1=copy.get("message_1", ""),
                        message_2=copy.get("message_2", ""), extra_messages=extra,
                        claims=copy.get("claims") or [], notes_for_reviewer="")


def copy_message_keys(copy: dict) -> list[str]:
    keys = [k for k in copy if k.startswith("message_") and k[8:].isdigit() and isinstance(copy[k], str)]
    return sorted(keys, key=lambda k: int(k[8:]))


# --------------------------------------------------------------------------- launch (Campaign Operator)
def launch(ap, name: str, cs):
    """Start the campaign's outreach tree. Emails in the tree: the email campaign is created first, with no
    one in it (each lead is added at its first email step). Starts on its own with auto_activate, or when a
    person tells the Operator to go ahead; once started it keeps running."""
    from gtm.operator import LaunchRecord
    from gtm.setup import for_autopilot
    cdir = ap.store.dir / "campaigns" / name
    seq = load(cdir)
    issues = problems(seq)
    if issues:
        ap._wait(cs, f"a person to fix the campaign's outreach steps ({issues[0]})")
        return None
    rec = LaunchRecord(cdir).load()
    if rec.get("sequence_started_at"):
        cs.stage = "live"
        return None
    if not (ap.cfg.auto_activate or "operator" in cs.go):
        ap._wait(cs, "a person to tell @Operator to start the outreach in the chat (it asks before sending)")
        return None
    setup = for_autopilot(ap)
    asks = setup.asks(email=uses_email(seq), linkedin=uses_linkedin(seq))
    if asks and not (uses_email(seq) and setup.email_ready):       # nothing in the tree could run yet
        ap._wait(cs, asks[0])
        return None
    if uses_email(seq) and not rec.get("campaign_id"):
        ap.pipe.launch(name, activate=False, only=set())
        rec = LaunchRecord(cdir).load()
        sender = ap.pipe.providers.sender
        if hasattr(sender, "send_step"):                             # our sender: one email at a time
            sender.update_campaign(rec["campaign_id"], {"driven": True})
    rec.update(status="active", sequence_started_at=now())
    LaunchRecord(cdir).save(rec)
    cs.stage = "live"
    ap.report.actions.append(f"{name}: outreach started ({_summary(seq)})")
    ap._emit("sequence.started", name, template=seq.get("template", ""), nodes=len(reachable(seq)))
    return None


def _summary(seq: dict) -> str:
    kinds = Counter(n.get("type") for n in _live_nodes(seq))
    parts = [f"{kinds[t]} {label}" for t, label in (("email", "email steps"), ("linkedin_invite", "invites"),
                                                    ("linkedin_message", "LinkedIn messages")) if kinds[t]]
    return ", ".join(parts) or "no steps"


def linkedin_only_started(ap, name: str) -> None:
    """A campaign without a tree and with email off (channels.json): the leads the LinkedIn step has taken
    count as out of the door, so the campaign finishes like any other instead of keeping its slot."""
    from gtm.operator import LaunchRecord
    cdir = ap.store.dir / "campaigns" / name
    taken = _load(cdir / "linkedin_state.json", {})
    store = LeadStore(cdir)
    leads, moved = store.load(), 0
    for lead in leads:
        if lead.status == "researched" and lead.email.lower() in taken:
            lead.move("uploaded")
            moved += 1
    if moved:
        store.save(leads)
    rec = LaunchRecord(cdir).load()
    if moved and rec.get("status") != "active":
        LaunchRecord(cdir).save({**rec, "status": "active", "channel": "linkedin"})


# --------------------------------------------------------------------------- the run
@dataclass
class Ctx:
    name: str
    dir: Path
    seq: dict
    leads: dict[str, Lead]
    state: dict
    copy: dict | None = None
    copy_checked: bool = False
    email_doc: object = None
    touched: set = field(default_factory=set)


class SequenceRunner:
    def __init__(self, ap, client=None, sleep=time.sleep, rng: random.Random | None = None):
        from gtm.linkedin import LinkedInRunner
        self.ap, self.store, self.dir = ap, ap.store, ap.store.dir
        self.li = LinkedInRunner(ap, client=client, sleep=sleep, rng=rng)
        self.li.slept = float(ap.__dict__.get("linkedin_slept", 0.0))
        self.li_ready: bool | None = None
        self.queue: list[tuple[Ctx, str, str]] = []
        self.counts: Counter = Counter()
        self._setup = None

    def now(self) -> datetime:
        return self.ap.wallclock()

    def setup(self):
        if self._setup is None:
            from gtm.setup import for_autopilot
            self._setup = for_autopilot(self.ap)
        return self._setup

    def _wait(self, text: str) -> None:
        self.ap.report.waiting.append(text)

    # ----- entry ------------------------------------------------------------------
    def run(self) -> None:
        names = [n for n in self.ap.campaigns() if present(self.dir / "campaigns" / n)]
        if not names:
            return
        from gtm import activity
        from gtm.autopilot import OutOfBudget
        activity.step("operator", "Running the outreach steps")
        ctxs = []
        for name in names:
            try:
                ctx = self._campaign(name)
            except OutOfBudget:
                raise
            except Exception as exc:  # noqa: BLE001 - one campaign must not stop the others
                log.exception("Outreach steps for %s failed", name)
                self.ap.report.errors.append(f"outreach steps in {name}: {type(exc).__name__}: {exc}"[:300])
                continue
            if ctx is not None:
                ctxs.append(ctx)
        try:
            self._linkedin()
        finally:
            for ctx in ctxs:
                _save(ctx.dir / "sequence_state.json", ctx.state)
                self._finish(ctx)
            for name in self.li.states:
                self.li._save_state(name)
            if self.li_ready:
                self.li.book.save()
            self.ap.__dict__["linkedin_slept"] = self.li.slept
            self._report()

    def _report(self) -> None:
        c = self.counts
        labels = (("visit", "profile visits"), ("follow", "follows"), ("like", "likes"), ("invite", "invitations"),
                  ("message", "LinkedIn messages"), ("email", "emails"))
        done = [f"{c[k]} {label}" for k, label in labels if c[k]]
        if done:
            self.ap.report.actions.append("Outreach steps: " + ", ".join(done)
                                          + (f"; {c['finished']} people finished" if c["finished"] else ""))

    def _campaign(self, name: str) -> Ctx | None:
        from gtm.operator import LaunchRecord
        cdir = self.dir / "campaigns" / name
        seq = load(cdir)
        issues = problems(seq)
        if issues:
            self._wait(f"{name}: a person to fix the outreach steps ({issues[0]})")
            return None
        if not LaunchRecord(cdir).load().get("sequence_started_at"):
            return None
        from gtm import agentspec
        if agentspec.paused(cdir):                     # an agent the person paused: no step runs, no one enters
            self._wait(f"{name}: {agentspec.PAUSED_WAIT}")
            return None
        gate = agentspec.ContactGate(cdir)
        store = LeadStore(cdir)
        all_leads = store.load()
        ctx = Ctx(name, cdir, seq, {contact_key(x): x for x in all_leads if contact_key(x)},
                  _load(cdir / "sequence_state.json", {}))
        if not isinstance(ctx.state, dict):
            ctx.state = {}
        if self.store.versions("sequence", name):
            from gtm.schemas import Sequence
            doc = self.store.load("sequence", Sequence, campaign=name)
            if refresh_default(cdir, len(doc.variants[0].steps) if doc.variants else 0):
                ctx.seq = load(cdir)
        # new leads enter at the start
        ready = ("qualified", "researched", "uploaded") if not uses_email(ctx.seq) else ("researched", "uploaded")
        t, entered = self.now(), 0
        for lead in all_leads:
            email = contact_key(lead)              # 'li:<id>' for a LinkedIn-only lead with no email
            if not email or email in ctx.state or lead.status not in ready or not gate.allows(lead):
                continue
            ctx.state[email] = {"node": ctx.seq["start"], "entered_at": _iso(t), "since": _iso(t), "history": [],
                                "done": False, "stop_reason": "",
                                **({"emailed_before": True} if lead.status == "uploaded" else {})}
            lead.move("uploaded")
            entered += 1
        if entered:
            store.save(all_leads)
            self.ap.report.actions.append(f"{name}: {entered} people started the outreach steps")
        for email, row in ctx.state.items():
            if isinstance(row, dict) and not row.get("done"):
                self._advance(ctx, email, row)
        return ctx

    def _finish(self, ctx: Ctx) -> None:
        """Everyone's path is done and no one else is coming: the campaign retires and frees its place."""
        cs = self.ap._campaign(ctx.name)
        if cs.retired or not ctx.state or not (cs.list_done or cs.stop_reason):
            return
        if any(not r.get("done") for r in ctx.state.values() if isinstance(r, dict)):
            return
        if any(x.status in ("qualified", "researched") for x in ctx.leads.values()):
            return
        cs.retired = True
        cs.verdict = cs.verdict or "finished: every lead went through the outreach steps"
        self.ap._put(ctx.name, cs)
        self.ap.report.actions.append(f"{ctx.name}: finished, every lead went through the outreach steps")

    # ----- moving one lead -----------------------------------------------------------
    def _next(self, row: dict, nid: str, node: dict, nxt, result: str, action: str = "") -> None:
        t = self.now()
        h = {"node": nid, "type": node.get("type", ""), "at": _iso(t), "result": result}
        if action:
            h["action"] = action
            self.counts[action] += 1
        row["history"] = [*(row.get("history") or []), h][-HISTORY_KEEP:]
        row["node"], row["since"] = nxt or None, _iso(t)
        row.pop("waiting_until", None)
        row.pop("li_errors", None)

    def _end(self, row: dict, reason: str) -> None:
        row.update(done=True, stop_reason=reason, ended_at=_iso(self.now()))
        row.pop("waiting_until", None)
        if not reason:
            self.counts["finished"] += 1

    def _li_row(self, ctx: Ctx, email: str) -> dict:
        return self.li._state(ctx.name).get(email) or {}

    def _stop_reason(self, ctx: Ctx, email: str) -> str:
        lead = ctx.leads.get(email)
        if lead is None or lead.status == "rejected":
            return "no longer in the list"
        if email in self.li._replied_anywhere():
            return "replied"
        blocked = self.li._suppressed()
        if email in blocked or email.split("@")[-1] in blocked:
            return "unsubscribed or not interested"
        lirow = self._li_row(ctx, email)
        if lirow.get("stage") == "stopped" and lirow.get("stop_reason") in PATH_STOPS:
            return PATH_STOPS[lirow["stop_reason"]]
        if lirow.get("stage") == "replied":
            return "replied"
        return ""

    def _zone(self, lead: Lead | None) -> str:
        from gtm.sending import zone_for
        return (zone_for(lead.location) if lead else None) or self.ap.cfg.booking.host_timezone or "America/New_York"

    def _advance(self, ctx: Ctx, email: str, row: dict) -> None:
        nodes = ctx.seq["nodes"]
        for _ in range(MAX_HOPS):
            if row.get("done"):
                return
            why = self._stop_reason(ctx, email)
            if why:
                return self._end(row, why)
            nid = row.get("node")
            node = nodes.get(nid) if nid else None
            if node is None or node.get("type") == "end":
                if node is not None:
                    self._next(row, nid, node, None, "end")
                return self._end(row, "")
            t, kind = self.now(), node.get("type")
            if kind == "wait":
                days = int(node.get("days") or 0)
                if days > 0:
                    until = _at(row.get("waiting_until"))
                    if until is None:
                        until = add_business_days(_at(row.get("since")) or t, days, self._zone(ctx.leads.get(email)))
                        row["waiting_until"] = _iso(until)
                    if t < until:
                        return
                self._next(row, nid, node, node.get("next"), f"waited {days} working day{'s' if days != 1 else ''}")
            elif kind == "condition":
                answer = self._check(ctx, email, row, node, t)
                if answer is None:
                    return
                self._next(row, nid, node, node.get("yes") if answer else node.get("no"), "yes" if answer else "no")
            elif kind == "email":
                result = self._email(ctx, email, row, node)
                if result is None:
                    return
                self._next(row, nid, node, node.get("next"), *result)
            elif kind in LINKEDIN_TYPES:
                self.queue.append((ctx, email, nid))
                return
            else:
                return self._end(row, "unknown step")
        log.warning("Lead %s passed %d steps in one run in %s", email, MAX_HOPS, ctx.name)

    # ----- checks --------------------------------------------------------------------
    def _check(self, ctx: Ctx, email: str, row: dict, node: dict, t: datetime) -> bool | None:
        """yes / no, or None while a check with a window is still waiting for its answer."""
        from gtm.providers.unipile import public_identifier
        lead, lirow, check = ctx.leads.get(email), self._li_row(ctx, email), node.get("check")
        if check == "has_email":
            return bool(lead and lead.email and lead.verification != "invalid")
        if check == "has_linkedin":
            return bool(lead and public_identifier(lead.linkedin_url)) and \
                "not found" not in str(lirow.get("stop_reason") or "")
        if check == "invite_pending":
            return lirow.get("stage") == "invited"
        if check == "linkedin_accepted":
            if lirow.get("stage") in CONNECTED or (lirow.get("accepted_at") and lirow.get("stage") != "stopped"):
                return True
            if lirow.get("stage") != "invited":         # never invited, no profile, or the invitation lapsed
                return False
        elif check == "replied":
            if email in self.li._replied_anywhere():
                return True
        else:
            return False
        within = int(node.get("within_days") or 7)
        deadline = (_at(row.get("since")) or t) + timedelta(days=within)
        if t >= deadline:
            return False
        row["waiting_until"] = _iso(deadline)
        return None

    # ----- email ---------------------------------------------------------------------
    def _email(self, ctx: Ctx, email: str, row: dict, node: dict) -> tuple | None:
        """One email node. (result, action) when the lead moves on, None while it has to wait."""
        from gtm.operator import LaunchRecord, lead_payload, required_variables, sender_first_name
        from gtm.schemas import BusinessBrain, Sequence
        step = int(node.get("step") or 1)
        lead = ctx.leads[email]
        if not lead.email or lead.verification == "invalid":
            return ("skipped: no email address", "")
        setup = self.setup()
        platform = setup.sender_name if setup.external_sender else "the email platform"
        if row.get("emailed_before"):
            return (f"handled by {platform}: they were in the email campaign before these steps started", "")
        sender = getattr(getattr(self.ap.pipe, "providers", None), "sender", None)
        if sender is None:
            self._wait(f"{ctx.name}: {setup.asks(linkedin=False)[0] if setup.asks(linkedin=False) else 'an email account'}")
            return None
        rec = LaunchRecord(ctx.dir).load()
        if rec.get("paused_reason"):
            self._wait(f"a person to check {ctx.name}: its emails are paused (bounces or complaints)")
            return None
        if not rec.get("campaign_id"):
            self._wait(f"{ctx.name}: the email campaign to be set up")
            return None
        driven = hasattr(sender, "send_step")
        if not driven and row.get("email_added"):
            return (f"handled by {platform}", "")
        if not self._caps().allows(ctx.name, "email"):
            self._wait(f"{ctx.name}: today's email limit for this agent is reached; more go out tomorrow")
            return None
        if str(node.get("voice") or "") == "personalized":
            return self._personal_email(ctx, email, row, node, lead, sender, rec, driven, platform)
        if not self.store.is_approved("sequence", ctx.name):
            self._wait(f"{ctx.name}: a person to approve the emails")
            return None
        if ctx.email_doc is None:
            ctx.email_doc = self.store.load("sequence", Sequence, campaign=ctx.name)
        doc = ctx.email_doc
        steps = len(doc.variants[0].steps) if doc.variants else 0
        if step > steps:
            return (f"skipped: the emails have no step {step}", "")
        missing = sorted(v for v in required_variables(doc) if not lead.variables.get(v))
        if missing:
            return (f"skipped: no {', '.join(missing)} for this person", "")
        brain = self.store.load("brain", BusinessBrain)
        company = (self.store.read_brief(ctx.name) or {}).get("sender_company") or brain.company_name
        payload = lead_payload(lead, sender_first_name(brain), company)
        try:
            if driven:
                if not sender.send_step(rec["campaign_id"], payload, step):
                    return ("skipped: this address is blocked, finished or in another campaign", "")
                result = f"email {step} queued"
            else:
                payload = self._with_personal_vars(ctx, email, payload)
                if payload is None:
                    return None
                sender.add_leads(rec["campaign_id"], [payload])
                result = f"added to {platform}, which sends the emails"
            if not rec.get("platform_active"):
                sender.activate(rec["campaign_id"])
                LaunchRecord(ctx.dir).save({**LaunchRecord(ctx.dir).load(), "platform_active": True})
        except Exception as exc:  # noqa: BLE001 - try again next run
            self.ap.report.errors.append(f"email step for {email} in {ctx.name}: {exc}"[:300])
            return None
        row["email_added"] = True
        self._caps().spend(ctx.name, "email")
        return (result, "email")

    def _personal_email(self, ctx: Ctx, email: str, row: dict, node: dict, lead, sender, rec: dict,
                        driven: bool, platform: str):
        """A unique email for this lead. Our mailboxes send it as this step. Instantly and Smartlead get
        every personal email in this tree before the lead is added, because they send the follow-ups."""
        from gtm.operator import LaunchRecord, lead_payload, sender_first_name
        from gtm.schemas import BusinessBrain
        step = int(node.get("step") or 1)
        written = self._one_personal_email(ctx, email, node, lead, row)
        if not written:
            return None
        subject, body = written
        try:
            brain = self.store.load("brain", BusinessBrain)
        except (FileNotFoundError, ValueError):
            self._wait(f"{ctx.name}: a company profile before a personal email can be written")
            return None
        company = (self.store.read_brief(ctx.name) or {}).get("sender_company") or brain.company_name
        payload = lead_payload(lead, sender_first_name(brain), company)
        try:
            if driven:
                if not sender.send_step(rec["campaign_id"], payload, step, message={"subject": subject, "body": body}):
                    return ("skipped: this address is blocked, finished or in another campaign", "")
                result = "personal email queued"
            else:
                payload = self._with_personal_vars(ctx, email, payload)
                if payload is None:
                    return None
                sender.add_leads(rec["campaign_id"], [payload])
                result = f"added to {platform}, which sends the emails"
            if not rec.get("platform_active"):
                sender.activate(rec["campaign_id"])
                LaunchRecord(ctx.dir).save({**LaunchRecord(ctx.dir).load(), "platform_active": True})
        except Exception as exc:  # noqa: BLE001 - try again next run
            self.ap.report.errors.append(f"personal email for {email} in {ctx.name}: {exc}"[:300])
            return None
        row["email_added"] = True
        self._caps().spend(ctx.name, "email")
        return (result, "email")

    def _one_personal_email(self, ctx: Ctx, email: str, node: dict, lead, row: dict) -> tuple[str, str] | None:
        """(subject, body) for this step, written once and kept. None leaves the lead here."""
        from gtm.autopilot import OutOfBudget
        nid = next((i for i, n in ctx.seq["nodes"].items() if n is node), "")
        saved = row.get("personal_email") if isinstance(row.get("personal_email"), dict) else {}
        cached = saved.get(nid) if isinstance(saved.get(nid), dict) else None
        if cached and str(cached.get("body") or "").strip():
            return str(cached.get("subject") or ""), str(cached["body"])
        try:
            self.ap._check_budget()
            subject, body = self._write_personal_email(ctx, email, node, lead, saved)
        except OutOfBudget as exc:
            self._wait(f"{ctx.name}: Claude credit to write a personal email ({exc})")
            return None
        except Exception as exc:  # noqa: BLE001 - one unwritten email must not stop the other leads
            if "credit balance is too low" in str(exc):
                self._wait(f"{ctx.name}: Claude credit to write a personal email")
                return None
            log.exception("Personal email for %s in %s failed", email, ctx.name)
            self.ap.report.errors.append(f"{ctx.name}: personal email for {email}: {type(exc).__name__}"[:300])
            return None
        if not body:
            self._wait(f"{ctx.name}: a personal email for {email} (the writer returned nothing)")
            return None
        if nid:
            row["personal_email"] = {**saved, nid: {"subject": subject, "body": body}}
        return subject, body

    def _write_personal_email(self, ctx: Ctx, email: str, node: dict, lead, saved: dict) -> tuple[str, str]:
        from gtm.agents.copywriter import write_personal_email
        from gtm.schemas import BusinessBrain, CampaignICP
        from gtm.signals import signal_line
        brain = self.store.load("brain", BusinessBrain)
        try:
            icp = self.store.load("campaign_icp", CampaignICP, campaign=ctx.name).model_dump(include={
                "segment_definition", "persona_role", "persona_titles", "angle_hypothesis", "pains_addressed",
                "perfect_fit_description"})
        except (FileNotFoundError, ValueError):
            icp = {}
        earlier = ""
        for item in saved.values():
            if isinstance(item, dict) and str(item.get("body") or "").strip():
                earlier = f"Subject: {item.get('subject') or ''}\n{item.get('body')}"
        return write_personal_email(
            self.ap.pipe.llm, self.ap.pipe.settings, brain=brain, icp=icp, brief=self.store.read_brief(ctx.name),
            lead={"first_name": lead.first_name, "last_name": lead.last_name, "title": lead.title,
                  "company": lead.company_name, "location": lead.location, "fit_reasons": lead.fit_reasons[:6],
                  "signal": lead.signal or {}, "signal_line": signal_line(lead)},
            step_brief=str(node.get("brief") or "")[:400], follow_up=bool(earlier), earlier=earlier)

    def _personal_nodes(self, ctx: Ctx) -> list[tuple[str, dict]]:
        return [(i, n) for i in reachable(ctx.seq)
                if (n := ctx.seq["nodes"].get(i)) and n.get("type") == "email" and n.get("voice") == "personalized"]

    def _with_personal_vars(self, ctx: Ctx, email: str, payload: dict) -> dict | None:
        """Fill personal_subject_N and personal_body_N for Instantly or Smartlead. None means wait."""
        nodes = self._personal_nodes(ctx)
        if not nodes:
            return payload
        lead, row = ctx.leads[email], ctx.state[email]
        texts: dict[int, tuple[str, str]] = {}
        for _nid, node in nodes:
            written = self._one_personal_email(ctx, email, node, lead, row)
            if not written:
                return None
            texts[int(node.get("step") or 1)] = written
        if not self._arm_personal_steps(ctx, sorted(texts)):
            self._wait(f"{ctx.name}: this email campaign already sends one message for everyone. "
                       "A personal email starts on the next campaign.")
            return None
        custom = dict(payload.get("custom_variables") or {})
        for step, (subject, body) in texts.items():
            custom[f"personal_subject_{step}"] = subject
            custom[f"personal_body_{step}"] = body
        return {**payload, "custom_variables": custom}

    def _arm_personal_steps(self, ctx: Ctx, steps: list[int]) -> bool:
        """Point those campaign steps at the per-lead variables, once, before anyone is in the campaign."""
        from gtm.operator import (LaunchRecord, build_sequences, personal_shell, with_personal_placeholders)
        from gtm.schemas import Sequence
        rec = LaunchRecord(ctx.dir).load()
        have = {int(x) for x in rec.get("personal_steps") or []}
        if set(steps) <= have:
            return True
        if any(isinstance(r, dict) and r.get("email_added") for r in ctx.state.values()):
            return False
        try:
            seq = self.store.load("sequence", Sequence, campaign=ctx.name)
        except (FileNotFoundError, ValueError):
            seq = personal_shell(ctx.name, steps)
        seq = with_personal_placeholders(seq, set(steps) | have)
        sender = getattr(getattr(self.ap.pipe, "providers", None), "sender", None)
        sender.update_campaign(rec["campaign_id"], {"sequences": build_sequences(seq)})
        LaunchRecord(ctx.dir).save({**LaunchRecord(ctx.dir).load(), "personal_steps": sorted(have | set(steps))})
        return True

    # ----- LinkedIn --------------------------------------------------------------------
    def _copy(self, ctx: Ctx) -> dict | None:
        """Approved LinkedIn copy for the campaign, or None (the reason goes to the run report)."""
        from gtm.linkedin import load_copy
        if not ctx.copy_checked:
            ctx.copy_checked = True
            copy = load_copy(ctx.dir)
            if copy.get("approved"):
                ctx.copy = copy
            elif self.store.versions("sequence", ctx.name):
                ctx.copy = self.li._copy(ctx.name)       # writes / approves like the LinkedIn step does
            else:
                self._wait(f"{ctx.name}: a person to approve the LinkedIn messages")
        return ctx.copy

    def _held(self, ctx: Ctx) -> bool:
        """Nothing goes out on LinkedIn while a shared message this tree uses is still waiting for approval.
        A step set to a personal message does not use that file. A tree with no shared copy (visits only,
        or personal messages) runs."""
        if not copy_keys(ctx.seq):
            return False
        return self._copy(ctx) is None

    def _linkedin(self) -> None:
        if not self.queue:
            return
        wanted = sorted({ctx.name for ctx, _, _ in self.queue})
        if self.li_ready is None:
            self.li_ready = self.li.prepare(wanted)
        if not self.li_ready:
            return
        t = self.now()
        plan: dict[str, list] = {}
        for ctx, email, nid in self.queue:
            if self._held(ctx):
                continue
            acc_id = self._account_for(ctx, email)
            if acc_id:
                plan.setdefault(acc_id, []).append((ctx, email, nid))
        usable = {a["account_id"]: a for a in self.li._usable()}
        budget = {}
        for acc_id in list(plan):
            acc = usable.get(acc_id)
            if acc is None:                                # resting, signed out or outside its hours
                plan.pop(acc_id)
                continue
            budget[acc_id] = {k: self.li._share(self.li.book.left(acc, k, t), acc, t)
                              for k in ("invite", "message", "visit", "follow", "like")}
        from gtm.linkedin import GAP_SECONDS, MAX_SLEEP_PER_RUN, in_hours
        caps = self._caps()                                # an agent's own daily limits
        first = True
        while plan:
            if not first:
                gap = self.li.rng.uniform(*GAP_SECONDS)
                if self.li.slept + gap > MAX_SLEEP_PER_RUN:
                    break
                self.li.sleep(gap)
                self.li.slept += gap
            first = False
            for acc_id in list(plan):
                acc, acts, left = self.li.accts[acc_id], plan[acc_id], budget[acc_id]
                def _kind(a):
                    return KIND[a[0].seq["nodes"][a[2]]["type"]]
                while acts and (left[_kind(acts[0])] <= 0 or not caps.allows(acts[0][0].name, _kind(acts[0]))):
                    acts.pop(0)                            # today's share for that kind is used: next run
                if not acts or self.li.book.entry(acc, self.now())["status"] != "ok" \
                        or acc_id in self.li.throttled or not in_hours(acc, self.now()):
                    plan.pop(acc_id)
                    continue
                ctx, email, nid = acts.pop(0)
                used = self._li_step(acc, ctx, email, nid)
                if used:
                    left[used] -= 1
                    caps.spend(ctx.name, used)
                row = ctx.state.get(email) or {}
                if row.get("node") != nid and not row.get("done"):
                    before = len(self.queue)
                    self._advance(ctx, email, row)         # light touches may follow at once
                    for item in self.queue[before:]:
                        if self._account_for(item[0], item[1]) == acc_id:
                            acts.append(item)
                if self.li.book.entry(acc, self.now())["status"] != "ok":
                    plan.pop(acc_id, None)

    def _caps(self):
        from gtm.agentspec import DailyLeft
        if getattr(self, "_daily", None) is None:
            self._daily = DailyLeft(self.dir, self.now())
        return self._daily

    def _account_for(self, ctx: Ctx, email: str) -> str:
        """The lead's LinkedIn account: the one it already has, else the campaign's least busy one."""
        st = self.li._state(ctx.name)
        row = st.get(email)
        if row and row.get("account_id") in self.li.accts:
            return row["account_id"]
        pool = [a["account_id"] for a in self.li._campaign_accounts(ctx.name)]
        if not pool:
            self._wait(f"{ctx.name}: an enabled LinkedIn account for this campaign (Settings → Integrations)")
            return ""
        load = Counter(r.get("account_id") for r in st.values() if isinstance(r, dict))
        acc_id = min(pool, key=lambda k: (load[k], k))
        st[email] = {**(row or {}), "stage": (row or {}).get("stage") or "queued", "account_id": acc_id,
                     "provider_id": (row or {}).get("provider_id", ""), "chat_id": (row or {}).get("chat_id", ""),
                     "queued_at": (row or {}).get("queued_at") or _iso(self.now()), "sequence": True}
        return acc_id

    def _li_step(self, acc: dict, ctx: Ctx, email: str, nid: str) -> str:
        """Run one LinkedIn node for one lead. Returns the daily budget it used ('' for none)."""
        from gtm.providers.unipile import Disconnected, PushBack, Throttled, UnipileError
        node, row = ctx.seq["nodes"][nid], ctx.state[email]
        lirow = self.li._state(ctx.name)[email]
        try:
            result, action, used = self._li_action(acc, ctx, email, node, lirow, nid)
        except (PushBack, Disconnected, Throttled) as exc:
            self.li._account_error(acc, exc)
            return ""
        except UnipileError as exc:
            lirow["last_error"] = str(exc)[:200]
            row["li_errors"] = int(row.get("li_errors") or 0) + 1
            if row["li_errors"] < MAX_LI_ERRORS:
                self.ap.report.errors.append(f"LinkedIn step for {email} in {ctx.name}: {exc}"[:300])
                return ""
            result, action, used = f"skipped: LinkedIn kept failing ({str(exc)[:80]})", "", ""
        if result is not None:
            self._next(row, nid, node, node.get("next"), result, action)
        self.li._save_state(ctx.name)
        self.li.book.save()
        return used

    def _personal_text(self, ctx: Ctx, email: str, nid: str, node: dict, lirow: dict) -> str:
        """The message for this lead and this step. Written once, then kept, so a retry does not ask again.
        A missing Claude credit leaves the lead on this step. It does not stop the rest of the run."""
        from gtm.autopilot import OutOfBudget
        row = ctx.state[email]
        saved = row.get("personal") if isinstance(row.get("personal"), dict) else {}
        cached = str(saved.get(nid) or "").strip()
        if cached:
            return cached
        try:
            self.ap._check_budget()
            text = self._write_personal(ctx, email, node, lirow, saved)
        except OutOfBudget as exc:
            self._wait(f"{ctx.name}: Claude credit to write a personal LinkedIn message ({exc})")
            return ""
        except Exception as exc:  # noqa: BLE001 - one unwritten message must not stop the other leads
            if "credit balance is too low" in str(exc):
                self._wait(f"{ctx.name}: Claude credit to write a personal LinkedIn message")
                return ""
            log.exception("Personal LinkedIn message for %s in %s failed", email, ctx.name)
            self.ap.report.errors.append(f"{ctx.name}: personal LinkedIn message for {email}: {type(exc).__name__}"[:300])
            return ""
        if not text:
            self._wait(f"{ctx.name}: a personal LinkedIn message for {email} (the writer returned nothing)")
            return ""
        row["personal"] = {**saved, nid: text}
        return text

    def _write_personal(self, ctx: Ctx, email: str, node: dict, lirow: dict, saved: dict) -> str:
        from gtm.agents.copywriter import write_personal_linkedin
        from gtm.schemas import BusinessBrain, CampaignICP
        from gtm.signals import signal_line
        lead = ctx.leads[email]
        try:
            brain = self.store.load("brain", BusinessBrain)
        except (FileNotFoundError, ValueError):
            return ""
        try:
            icp = self.store.load("campaign_icp", CampaignICP, campaign=ctx.name).model_dump(include={
                "segment_definition", "persona_role", "persona_titles", "angle_hypothesis", "pains_addressed",
                "perfect_fit_description"})
        except (FileNotFoundError, ValueError):
            icp = {}
        earlier = ""
        if lirow.get("messaged_at"):
            earlier = next((str(v) for v in saved.values() if str(v).strip()), "")
        return write_personal_linkedin(
            self.ap.pipe.llm, self.ap.pipe.settings, brain=brain, icp=icp, brief=self.store.read_brief(ctx.name),
            lead={"first_name": lead.first_name, "last_name": lead.last_name, "title": lead.title,
                  "company": lead.company_name, "location": lead.location, "fit_reasons": lead.fit_reasons[:6],
                  "signal": lead.signal or {}, "signal_line": signal_line(lead)},
            step_brief=str(node.get("brief") or "")[:400], follow_up=bool(lirow.get("messaged_at")), earlier=earlier)

    def _li_action(self, acc: dict, ctx: Ctx, email: str, node: dict, lirow: dict, nid: str) -> tuple:
        """(result or None to stay, history action, daily budget used)."""
        from gtm.providers.unipile import NotFound, Unipile, public_identifier
        lead, kind, t = ctx.leads[email], node["type"], self.now()
        if self._held(ctx):
            return None, "", ""                         # waits for approved LinkedIn copy
        if not public_identifier(lead.linkedin_url):
            if lirow.get("stage") in (None, "", "queued"):
                lirow.update(stage="skipped", stop_reason="no LinkedIn profile")
            return "skipped: no LinkedIn profile", "", ""
        if lirow.get("stage") == "skipped":
            return f"skipped: {lirow.get('stop_reason') or 'no LinkedIn profile'}", "", ""
        if kind == "linkedin_invite":
            if lirow.get("stage") == "invited":
                return "already invited", "", ""
            if lirow.get("stage") in CONNECTED:
                return "already connected", "", ""
            key = str(node.get("note") or "")
            note = (self._copy(ctx) or {}).get(key, "") if key else ""
            used = self.li._invite(acc, ctx.name, lirow, lead, {"invite_note": bool(key)}, {"invite_note": note})
            stage = lirow.get("stage")
            if used:
                return ("invited" + (" with a note" if note.strip() else "")), "invite", used
            if stage == "accepted":
                return "already connected", "", ""
            if stage == "invited":
                return "invitation already pending", "", ""
            return f"skipped: {lirow.get('stop_reason') or 'could not invite'}", "", ""
        if kind == "linkedin_message":
            if lirow.get("stage") not in CONNECTED:
                return "skipped: not connected on LinkedIn", "", ""
            if str(node.get("voice") or "") == "personalized":
                text = self._personal_text(ctx, email, nid, node, lirow)
                if not str(text).strip():
                    return None, "", ""              # stays on this step until a message is written
            else:
                key = str(node.get("copy") or "")
                text = (self._copy(ctx) or {}).get(key, "")
                if not str(text).strip():
                    return f"skipped: no text for {key or 'this message'}", "", ""
            which = "message_2" if lirow.get("messaged_at") else "message_1"
            used = self.li._message(acc, ctx.name, lirow, lead, {which: text}, which)
            if used:
                return "messaged", "message", used
            if lirow.get("stage") == "stopped":
                return None, "", ""                    # the owner writes to them: the path stops next
            return None, "", ""                        # they wrote first: the reply step reads it
        # light touches need the member id: reading the profile is itself the visit
        pid = public_identifier(lead.linkedin_url)
        try:
            profile = self.li.client.profile(acc["account_id"], pid)
        except NotFound:
            lirow.update(stage="skipped", stop_reason="LinkedIn profile not found")
            return "skipped: LinkedIn profile not found", "", ""
        m = Unipile.member(profile)
        remember_images(ctx.dir, lead, Unipile.photo(profile), Unipile.company_logo(profile))
        if not m["id"]:
            return "skipped: LinkedIn profile not found", "", ""
        lirow.update(provider_id=m["id"], member_id=m["member_id"], public_id=m["public_identifier"] or pid)
        if m["network_distance"] == "FIRST_DEGREE" and lirow.get("stage") in (None, "", "queued"):
            from gtm.agentspec import setting
            if setting(ctx.dir, "skip_connections"):     # an agent told to leave the account's connections alone
                self.li._stop(lirow, "already a connection")
                return "skipped: already a LinkedIn connection", "", ""
            lirow.update(stage="accepted", accepted_at=_iso(t), first_degree=True)
        if kind == "linkedin_visit":
            token = Unipile.visit_token(profile)
            if token:
                self.li.client.visit_profile(acc["account_id"], token)
            self.li.book.record(acc, "visit", t)
            return "visited their profile", "visit", "visit"
        if kind == "linkedin_follow":
            try:
                self.li.client.follow(acc["account_id"], m["id"])
            except NotFound:
                return "skipped: could not follow", "", ""
            except Exception as exc:  # noqa: BLE001 - already following is fine; account errors re-raise
                from gtm.providers.unipile import Disconnected, PushBack, Throttled
                if isinstance(exc, (PushBack, Disconnected, Throttled)) or "already" not in str(exc).lower():
                    raise
                return "already following", "", ""
            self.li.book.record(acc, "follow", t)
            return "followed", "follow", "follow"
        if kind == "linkedin_like_post":
            post = self.li.client.latest_post(acc["account_id"], m["id"])
            if not post or not post.get("id"):
                return "no recent post to like", "", ""
            if post.get("user_reacted"):
                return "already liked their latest post", "", ""
            if (post.get("permissions") or {}).get("can_react") is False:
                return "their latest post cannot be liked", "", ""
            self.li.client.react(acc["account_id"], str(post["id"]), "linkedin_like")
            self.li.book.record(acc, "like", t)
            return "liked their latest post", "like", "like"
        return "skipped: unknown LinkedIn step", "", ""


def run(ap) -> None:
    """The autopilot's step for outreach trees. Tests inject `ap.linkedin_client`, `ap.linkedin_sleep` and
    `ap.linkedin_rng`."""
    SequenceRunner(ap, client=getattr(ap, "linkedin_client", None),
                   sleep=getattr(ap, "linkedin_sleep", time.sleep), rng=getattr(ap, "linkedin_rng", None)).run()


# --------------------------------------------------------------------------- results
def counts(client_dir: Path, since: datetime | None = None, until: datetime | None = None) -> dict:
    """What the outreach trees did (all campaigns), from sequence_state.json histories: visits, follows,
    likes, invites, messages and emails sent, and people who finished or stopped."""
    out = Counter(visits=0, follows=0, likes=0, invites=0, messages=0, emails=0, finished=0, stopped=0)
    names = {"visit": "visits", "follow": "follows", "like": "likes", "invite": "invites", "message": "messages",
             "email": "emails"}

    def inside(value) -> bool:
        t = _at(value)
        return t is not None and (since is None or t >= since) and (until is None or t <= until)
    for path in sorted(Path(client_dir).glob("campaigns/*/sequence_state.json")):
        rows = _load(path, {})
        for row in rows.values() if isinstance(rows, dict) else []:
            if not isinstance(row, dict):
                continue
            for h in row.get("history") or []:
                if isinstance(h, dict) and h.get("action") in names and inside(h.get("at")):
                    out[names[h["action"]]] += 1
            if row.get("done") and inside(row.get("ended_at")):
                out["stopped" if row.get("stop_reason") else "finished"] += 1
    return dict(out)


def node_progress(campaign_dir: Path) -> dict:
    """Per node: people on it now, people who went through it, and its results (for the app's overlay)."""
    rows = _load(Path(campaign_dir) / "sequence_state.json", {})
    out: dict[str, dict] = {}
    for row in rows.values() if isinstance(rows, dict) else []:
        if not isinstance(row, dict):
            continue
        if row.get("node") and not row.get("done"):
            out.setdefault(row["node"], {"now": 0, "passed": 0, "results": Counter()})["now"] += 1
        for h in row.get("history") or []:
            if isinstance(h, dict) and h.get("node"):
                n = out.setdefault(h["node"], {"now": 0, "passed": 0, "results": Counter()})
                n["passed"] += 1
                n["results"][str(h.get("result", "")).split(":")[0]] += 1
    return {k: {**v, "results": dict(v["results"])} for k, v in out.items()}
