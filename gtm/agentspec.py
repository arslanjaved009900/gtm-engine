"""Agents a person built in the app's Create Agent wizard: campaigns/<c>/agent.json.

Customers call a campaign an Agent. The app writes, next to the usual brief.yaml, sequence.json and
channels.json, an `agent.json`:

    {"version": 1, "name", "sourcing": "on" | "off", "outreach": "on" | "off",     # older files: "status"
     "created_at", "created_by",
     "source": {"kind": "website" | "words" | "lookalike" | "signals" | "csv", "detail": {...}},
     "icp": {summary, job_titles, seniority, industries, company_types, employee_ranges, locations,
             technologies, keywords, qualification, exclusions},
     "goal": "meetings" | "conversations", "channels": "multi" | "linkedin" | "email",
     "senders": {"linkedin": [account ids], "mailboxes": [emails]},          # [] = all
     "settings": {"skip_connections", "check_each_lead", "approve_messages"},
     "limits": {"invites_per_day", "messages_per_day", "emails_per_day"},     # null = the account's caps
     "instructions": [{"id", "text", "at", "by", "source", "active"}],
     "preview": {"kept": [lead], "rejected": [{"lead", "reason"}]}}

The app owns agent.json; the engine never writes it. The engine keeps `agent_state.json` (the ICP hash it
derived from, whether the preview was seeded, a pending "find more leads", and each run `waiting`: what the
agent waits for, in the run report's plain sentences, with `waiting_at`), and for every campaign writes
`stats.json` (the Agents list's numbers and a 90-day daily series) and appends to `activity.jsonl` (the last
500 events). For agents it also proposes actions in `suggestions.json` and works through `requests.json`.

Every file has exactly one writer, because a run pushes whole files back: the app appends its own events to
`activity_app.jsonl` (readers merge both feeds), records the person's decisions on suggestions in
`suggestions_state.json`, and writes `requests.json`; the engine records what it did with each request in
`requests_done.json` and never rewrites requests.json.

What an agent changes, compared with a campaign the Strategist planned:

1. Target: the campaign ICP is built from agent.json.icp. Search filters are the person's, mapped in code;
   the ICP Strategist (with the business profile) only writes the rest. It is approved by "wizard". A new
   ICP in agent.json (its hash changes) derives a new version.
2. Preview: the kept leads are first in the list; the rejected ones, and anyone rejected in approvals, are
   never contacted. Exclusions and rejection reasons become disqualifiers, and a kept lead whose company
   plainly matches an exclusion is rejected with that reason. A kept lead carries its Apollo id (bulk match
   finds it by id) and LinkedIn URL; a surname Apollo masked ("We***s") is treated as unknown.
3. Switches: `outreach` off (also a missing or unreadable agent.json) means nothing goes out on any channel:
   the email platform's campaign is paused, outreach steps and LinkedIn wait, answers stay drafts. `sourcing`
   off means no search and no list growth: people already found are still enriched, checked and prepared.
   An older `status` maps paused to both off and running to both on. Defaults: sourcing on, outreach off.
4. Settings: skip_connections, check_each_lead (approvals.jsonl, kind "lead"), approve_messages (the Reply
   Handler's approvals ladder, gtm/approvals.py).
5. Goal: "meetings" asks for a meeting (cta_type "meeting"), "conversations" for interest (interest_check).
6. Senders: only the chosen LinkedIn accounts and mailboxes send for the agent.
7. Limits: the agent's own daily invitations, LinkedIn messages and emails, never above the accounts' caps.
8. Instructions: the active ones go into every sub-agent prompt for the campaign (ICP Strategist and
   Copywriter through the brief's notes, List Qualifier, Reply Handler, Performance Analyst).
9. Signals: an agent whose source is "signals", or whose `signals` lists are not empty, also finds leads
   from LinkedIn intent signals once a day (gtm/signals.py); stats.json gets "signals" per group.

Campaigns without agent.json send, source and decide exactly as before; they only get stats.json and
activity.jsonl.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from pathlib import Path

from gtm.leads import Lead, LeadStore, jsonl_lines, now, real_name

log = logging.getLogger(__name__)

AGENT = "agent.json"
STATE = "agent_state.json"
STATS = "stats.json"
WIZARD = "wizard"
PAUSED_WAIT = "outreach paused by you (lists and messages are still prepared; nothing is sent until you start it)"
SOURCING_OFF = "lead sourcing paused by you (no new leads are looked for; the ones found still go ahead)"
INSTRUCTIONS_HEADING = "The customer's instructions for this agent"
ACTIVITY = "activity.jsonl"
SUGGESTIONS = "suggestions.json"
REQUESTS = "requests.json"
ACTIVITY_APP = "activity_app.jsonl"            # the app's own events: the app is its only writer
SUGGESTIONS_STATE = "suggestions_state.json"   # the person's decisions on suggestions, written by the app
REQUESTS_DONE = "requests_done.json"           # the engine's results for requests.json (never rewritten)
ACTIVITY_KEEP = 500
DAILY_DAYS = 90
LIMIT_KEYS = ("invites_per_day", "messages_per_day", "emails_per_day")
DEFAULT_SETTINGS = {"skip_connections": True, "check_each_lead": False, "approve_messages": True}
ICP_LISTS = ("job_titles", "seniority", "industries", "company_types", "employee_ranges", "locations",
             "technologies", "keywords", "qualification", "exclusions")
NOT_A_PERSON = {"out_of_office", "bounce_or_auto", "reminder"}
TOUCHES = ("email", "invite", "message")        # outreach actions that count as contacting someone
DROPPED_PREFIX = "rejected by you"


# --------------------------------------------------------------------------- files
def _cdir(client_dir: Path, campaign: str) -> Path:
    return Path(client_dir) / "campaigns" / campaign


def _read(path: Path, default):
    try:
        return json.loads(path.read_text()) if path.exists() else default
    except ValueError:
        log.warning("Ignoring unreadable %s", path)
        return default


def _write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    os.replace(tmp, path)


def load(campaign_dir: Path) -> dict | None:
    """agent.json, or None when the campaign was not made in the wizard. An unreadable file still marks the
    campaign as an agent (paused, so nothing goes out until the app writes it again)."""
    path = Path(campaign_dir) / AGENT
    if not path.exists():
        return None
    data = _read(path, None)
    if not isinstance(data, dict):
        return {"status": "paused", "unreadable": True}
    return data


def is_agent(campaign_dir: Path) -> bool:
    return (Path(campaign_dir) / AGENT).exists()


def _switch(spec: dict, key: str, default: bool) -> bool:
    """One of the two switches ("on" / "off"; true / false accepted). An older agent.json with `status`
    maps paused to both off and running to both on."""
    if spec.get("unreadable"):
        return False
    if key in spec:
        v = spec[key]
        return v is True or str(v).strip().lower() in ("on", "true", "active", "running")
    if "status" in spec:
        return str(spec.get("status")) == "running"
    return default


def outreach_on(campaign_dir: Path) -> bool:
    """Whether the agent may send on any channel. True for campaigns without agent.json."""
    spec = load(campaign_dir)
    return spec is None or _switch(spec, "outreach", False)


def sourcing_on(campaign_dir: Path) -> bool:
    """Whether the agent may look for new leads. True for campaigns without agent.json. An agent built on the
    person's own list (CSV) with no target to search by never searches: it works through that list."""
    spec = load(campaign_dir)
    if spec is None:
        return True
    source = spec.get("source") if isinstance(spec.get("source"), dict) else {}
    icp = spec.get("icp") if isinstance(spec.get("icp"), dict) else {}
    if source.get("kind") == "csv" and not (icp.get("job_titles") or icp.get("industries") or icp.get("keywords")):
        return False
    return _switch(spec, "sourcing", True)


def paused(campaign_dir: Path) -> bool:
    """Outreach is off for this agent: nothing goes out. Campaigns without agent.json are never paused."""
    return not outreach_on(campaign_dir)


def limits(campaign_dir: Path) -> dict:
    """The agent's own daily limits (None: only the account's or mailbox's caps apply)."""
    raw = (load(campaign_dir) or {}).get("limits")
    raw = raw if isinstance(raw, dict) else {}
    out = {}
    for k in LIMIT_KEYS:
        try:
            out[k] = max(0, int(raw[k])) if raw.get(k) is not None else None
        except (TypeError, ValueError):
            out[k] = None
    return out


LIMIT_FOR = {"invite": "invites_per_day", "message": "messages_per_day", "email": "emails_per_day"}


def used_today(campaign_dir: Path, at=None) -> dict:
    """Invitations, LinkedIn messages and emails this campaign sent today (UTC), from its own files."""
    from datetime import datetime, timezone
    at = at or datetime.now(timezone.utc)
    day = (at.astimezone(timezone.utc) if at.tzinfo else at).date().isoformat()
    cdir, out = Path(campaign_dir), {"invite": 0, "message": 0, "email": 0}
    for row in (_read(cdir / "sequence_state.json", {}) or {}).values():
        for h in (row.get("history") or []) if isinstance(row, dict) else []:
            if isinstance(h, dict) and h.get("action") in out and str(h.get("at") or "")[:10] == day:
                out[h["action"]] += 1
    for row in (_read(cdir / "linkedin_state.json", {}) or {}).values():
        if isinstance(row, dict) and not row.get("sequence"):
            out["invite"] += str(row.get("invited_at") or "")[:10] == day
            out["message"] += sum(str(row.get(f) or "")[:10] == day for f in ("messaged_at", "followed_up_at"))
    return out


class DailyLeft:
    """What each agent may still send today under its own limits (None: no limit of its own; the account's
    and mailbox's caps still apply). Read once from the files, then counted down as this run sends."""

    def __init__(self, client_dir: Path, at=None):
        self.client_dir, self.at, self.left = Path(client_dir), at, {}

    def _load(self, name: str) -> dict:
        if name not in self.left:
            cdir = _cdir(self.client_dir, name)
            lim, used = limits(cdir), None
            self.left[name] = {}
            for kind, key in LIMIT_FOR.items():
                if lim[key] is None:
                    self.left[name][kind] = None
                else:
                    used = used if used is not None else used_today(cdir, self.at)
                    self.left[name][kind] = max(0, lim[key] - used[kind])
        return self.left[name]

    def allows(self, name: str, kind: str) -> bool:
        n = self._load(name).get(kind)
        return n is None or n > 0

    def spend(self, name: str, kind: str) -> None:
        d = self._load(name)
        if d.get(kind) is not None:
            d[kind] = max(0, d[kind] - 1)


def instructions(campaign_dir: Path) -> list[str]:
    """The customer's active standing orders for this agent, in plain words."""
    raw = (load(campaign_dir) or {}).get("instructions")
    out = []
    for i in raw if isinstance(raw, list) else []:
        if isinstance(i, str) and i.strip():
            out.append(i.strip())
        elif isinstance(i, dict) and i.get("active", True) is not False and str(i.get("text") or "").strip():
            out.append(str(i["text"]).strip())
    return out


def instructions_text(campaign_dir: Path) -> str:
    """The heading and the active instructions, for any sub-agent prompt about this campaign ('' if none)."""
    items = instructions(campaign_dir)
    return f"{INSTRUCTIONS_HEADING}:\n" + "\n".join(f"- {x}" for x in items) if items else ""


def settings(spec: dict | None) -> dict:
    raw = (spec or {}).get("settings")
    raw = raw if isinstance(raw, dict) else {}
    return {k: bool(raw.get(k, v)) for k, v in DEFAULT_SETTINGS.items()}


def setting(campaign_dir: Path, key: str) -> bool:
    """One wizard setting for an agent; False for a campaign without agent.json."""
    spec = load(campaign_dir)
    return spec is not None and settings(spec)[key]


def _list(value) -> list[str]:
    if isinstance(value, str):
        value = [value]
    return [str(x).strip() for x in value or [] if str(x).strip()] if isinstance(value, list) else []


def person_icp(spec: dict) -> dict:
    """agent.json.icp with every list present and clean."""
    raw = spec.get("icp") if isinstance(spec.get("icp"), dict) else {}
    return {"summary": str(raw.get("summary") or "").strip(), **{k: _list(raw.get(k)) for k in ICP_LISTS}}


def icp_hash(spec: dict) -> str:
    return hashlib.sha256(json.dumps(person_icp(spec), sort_keys=True).encode()).hexdigest()[:16]


def senders(spec: dict | None) -> dict:
    raw = (spec or {}).get("senders")
    raw = raw if isinstance(raw, dict) else {}
    return {"linkedin": _list(raw.get("linkedin")), "mailboxes": [e.lower() for e in _list(raw.get("mailboxes"))]}


def linkedin_accounts(campaign_dir: Path) -> list[str]:
    """The LinkedIn accounts the agent may use ([] = all, and for campaigns without agent.json)."""
    return senders(load(campaign_dir))["linkedin"]


def cta_for(spec: dict) -> str:
    return "interest_check" if str(spec.get("goal") or "meetings") == "conversations" else "meeting"


def state(campaign_dir: Path) -> dict:
    data = _read(Path(campaign_dir) / STATE, {})
    return data if isinstance(data, dict) else {}


def save_state(campaign_dir: Path, data: dict) -> None:
    _write(Path(campaign_dir) / STATE, data)


# --------------------------------------------------------------------------- who a lead is
def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def _domain(text: str) -> str:
    return re.sub(r"^(https?://)?(www\.)?", "", str(text or "").strip().lower()).split("/")[0]


def person_keys(*, name: str = "", company: str = "", domain: str = "", email: str = "",
                linkedin_url: str = "") -> set[str]:
    """Ways to recognise one person across sources: email, LinkedIn id, and name at company."""
    from gtm.providers.unipile import public_identifier
    keys = set()
    if email and "@" in email:
        keys.add("email:" + email.strip().lower())
    pid = public_identifier(linkedin_url)
    if pid:
        keys.add("li:" + pid.lower())
    who = _norm(" ".join(w for w in str(name or "").split() if "*" not in w))   # a masked surname is unknown
    where = _domain(domain) or _norm(company)
    if who and where:
        keys.add(f"name:{who}|{where}")
        if domain and _norm(company):
            keys.add(f"name:{who}|{_norm(company)}")
    return keys


def lead_keys(lead: Lead) -> set[str]:
    return person_keys(name=f"{lead.first_name} {lead.last_name}", company=lead.company_name,
                       domain=lead.company_domain, email=lead.email, linkedin_url=lead.linkedin_url)


def preview_keys(p: dict) -> set[str]:
    p = p if isinstance(p, dict) else {}
    return person_keys(name=str(p.get("name") or ""), company=str(p.get("company") or ""),
                       domain=str(p.get("domain") or ""), email=str(p.get("email") or ""),
                       linkedin_url=str(p.get("linkedin_url") or ""))


def _preview(spec: dict) -> tuple[list[dict], list[dict]]:
    raw = spec.get("preview") if isinstance(spec.get("preview"), dict) else {}
    kept = [x for x in raw.get("kept") or [] if isinstance(x, dict)]
    rejected = []
    for x in raw.get("rejected") or []:
        if isinstance(x, dict):
            lead = x.get("lead") if isinstance(x.get("lead"), dict) else x
            rejected.append({"lead": lead, "reason": str(x.get("reason") or "").strip()})
    return kept, rejected


def rejection_reasons(spec: dict) -> list[str]:
    return list(dict.fromkeys(r["reason"] for r in _preview(spec)[1] if r["reason"]))


def never_contact(campaign_dir: Path) -> dict[str, str]:
    """Identity key -> why: people the person rejected in the preview or in lead approvals."""
    from gtm.approvals import lead_approvals
    spec = load(campaign_dir)
    if spec is None:
        return {}
    out: dict[str, str] = {}
    for r in _preview(spec)[1]:
        for k in preview_keys(r["lead"]):
            out[k] = f"{DROPPED_PREFIX} in the preview" + (f": {r['reason']}" if r["reason"] else "")
    for row in lead_approvals(campaign_dir).values():
        if row.get("status") == "rejected":
            why = f"{DROPPED_PREFIX} in approvals" + (f": {row['reason']}" if row.get("reason") else "")
            for k in row.get("person_keys") or []:
                out[k] = why
    return out


class ContactGate:
    """Whether a lead of this campaign may get its first touch now. Everyone may, unless the campaign is an
    agent: then never anyone the person rejected, and with check_each_lead only leads a person approved."""

    def __init__(self, campaign_dir: Path):
        from gtm.approvals import lead_approvals
        self.spec = load(campaign_dir)
        self.active = self.spec is not None
        self.blocked = never_contact(campaign_dir) if self.active else {}
        self.check = self.active and settings(self.spec)["check_each_lead"]
        self.decisions = lead_approvals(campaign_dir) if self.check else {}

    def why_not(self, lead: Lead) -> str:
        if not self.active:
            return ""
        hit = lead_keys(lead) & set(self.blocked)
        if hit:
            return self.blocked[sorted(hit)[0]]
        if self.check and lead.status != "uploaded":
            row = self.decisions.get(lead.key) or {}
            if row.get("status") != "approved":
                return "waiting for you to check this lead" if row.get("status") != "rejected" else \
                    f"{DROPPED_PREFIX} in approvals"
        return ""

    def allows(self, lead: Lead) -> bool:
        return not self.why_not(lead)


# --------------------------------------------------------------------------- replies
def may_answer(ap, campaign: str) -> bool:
    """Whether the Reply Handler may send an answer (or a follow-up, or a meeting note) for this campaign on
    its own: the client's reply mode is "send", and for an agent it is running and, with approve_messages,
    the approvals ladder has earned it (promoted, or enough drafts approved unchanged)."""
    if getattr(getattr(ap, "cfg", None), "reply_mode", "") != "send":
        return False
    if not campaign:
        return True
    cdir = _cdir(ap.store.dir, campaign)
    spec = load(cdir)
    if spec is None:
        return True
    if paused(cdir):
        return False
    if settings(spec)["approve_messages"]:
        from gtm.approvals import load_autonomy, ready_for_promotion
        rep = load_autonomy(ap.store.dir)["replies"]
        earned = bool(rep.get("promoted_at")) or (getattr(ap.cfg, "reply_auto_promote", True)
                                                 and ready_for_promotion(rep))
        return earned
    return True


# --------------------------------------------------------------------------- the target
def apply_person_icp(icp, pi: dict, rejected: list[str]):
    """The person's filters over the model's draft: the search is exactly what they chose."""
    from gtm.schemas import SearchFilters
    words = list(dict.fromkeys([*pi["industries"], *pi["company_types"], *pi["keywords"]]))
    filters = SearchFilters(person_titles=pi["job_titles"] or icp.search_filters.person_titles,
                            person_seniorities=pi["seniority"], industries_or_keywords=words,
                            employee_ranges=pi["employee_ranges"], locations=pi["locations"],
                            technologies=pi["technologies"], job_posting_keywords=[], exclude_keywords=[])
    disq = list(dict.fromkeys([*icp.disqualifiers, *pi["exclusions"],
                               *(f"like a lead the client rejected: {r}" for r in rejected)]))
    return icp.model_copy(update={"search_filters": filters, "persona_titles": pi["job_titles"] or icp.persona_titles,
                                  "disqualifiers": disq})


def ensure_icp(ap, name: str, cs, feedback: str = "") -> bool | None:
    """The agent's campaign target: derived when there is none, when agent.json's ICP changed, or when a
    person asked for a change in the team chat. Saved and approved by "wizard". True when it wrote one."""
    from gtm.agents.icp import fill_campaign_icp
    from gtm.pipeline import with_feedback
    from gtm.schemas import BusinessBrain, CampaignICP, GeneralICP
    s, cdir = ap.store, _cdir(ap.store.dir, name)
    spec = load(cdir) or {}
    st, h = state(cdir), icp_hash(spec)
    had = bool(s.versions("campaign_icp", name))
    if had and st.get("icp_hash") == h and not cs.pending_target and not feedback:
        return None
    source0 = spec.get("source") if isinstance(spec.get("source"), dict) else {}
    if had and source0.get("kind") == "campaign" and "icp_hash" not in st and not cs.pending_target \
            and not feedback:
        # A running campaign the person turned into an agent: its ICP was copied from the campaign's own
        # target, so adopt that target as it is (no rewrite, no restarted search). Later edits rebuild it.
        save_state(cdir, {**st, "icp_hash": h, "icp_version": s.versions("campaign_icp", name)[-1],
                          "icp_at": now(), "icp_adopted": True})
        return None
    s.require_approved("brain", gate="G1")
    ap._check_budget()
    from gtm import activity
    activity.step("icp", "Writing the agent's target from what you chose", name)
    words, cs.pending_target = cs.pending_target, ""
    brief = with_feedback(ap.pipe._brief(name),
                          "; ".join(x for x in (f"From the team: {words}" if words else "", feedback) if x))
    general = s.load("general_icp", GeneralICP) if s.is_approved("general_icp") else None
    pi, source = person_icp(spec), spec.get("source") if isinstance(spec.get("source"), dict) else {}
    icp = fill_campaign_icp(ap.pipe.llm, ap.pipe.settings, s.load("brain", BusinessBrain), general, brief, pi,
                            source)
    icp = apply_person_icp(CampaignICP.model_validate(icp.model_dump()), pi, rejection_reasons(spec))
    v = s.save("campaign_icp", icp, campaign=name)
    s.approve("campaign_icp", by=WIZARD, campaign=name)
    if had and st.get("icp_hash") != h:                 # new filters: the search starts again
        leads = LeadStore(cdir)
        leads.save_state({**leads.state(), "exhausted": False, "next_page": 1})
    save_state(cdir, {**state(cdir), "icp_hash": h, "icp_version": v, "icp_at": now()})
    cs.redos.pop("campaign_icp", None)
    cs.stage = "target_written"
    ap.report.actions.append(f"{name}: campaign target v{v} written from the agent's ICP"
                             + (" (changed in the app)" if had and not words else "")
                             + (" from the team chat" if words else ""))
    ap._emit("agent.icp", name, version=v, icp_hash=h)
    return True


# --------------------------------------------------------------------------- each run
KEPT = "kept by you in the preview"
EXCLUDED_PREFIX = "matches your exclusion"


def _lead_from_preview(p: dict, apollo: bool = False) -> Lead:
    """A preview lead (or a row of the person's own list) as a lead. `apollo`: the preview came from Apollo's
    people search, so a bare `id` is the Apollo person id: bulk match finds the person by it. A surname Apollo
    masked ("We***s") is unknown: it is left empty, and enrichment fills in the real one."""
    name = str(p.get("name") or "").strip()
    first, _, last = name.partition(" ")
    first = str(p.get("first_name") or "").strip() or first
    last = real_name(str(p.get("last_name") or "").strip() or last.strip())
    src = str(p.get("source") or "").strip().lower()
    sid = str(p.get("source_id") or p.get("apollo_id") or p.get("id") or "").strip()
    if apollo and sid and not src:
        src = "apollo"
    if not (src and sid):
        ident = sorted(preview_keys(p)) or [json.dumps(p, sort_keys=True)]
        src, sid = "preview", hashlib.sha1(ident[0].encode()).hexdigest()[:16]
    info = {k: str(p[k]) for k in ("industry", "employees") if p.get(k) not in (None, "")}
    if "employees" in info:
        info["estimated_num_employees"] = info["employees"]
    return Lead(key=f"{src}:{sid}", source=src, source_id=sid, first_name=first, last_name=last,
                title=str(p.get("title") or ""), linkedin_url=str(p.get("linkedin_url") or "").strip(),
                location=str(p.get("location") or ""), company_name=str(p.get("company") or ""),
                company_domain=_domain(p.get("domain") or ""), company_info=info,
                photo_url=p.get("photo_url") or p.get("photo") or "",
                company_logo_url=p.get("logo_url") or p.get("company_logo_url") or "",
                email=str(p.get("email") or "").strip().lower(), fit_score=100, fit_reasons=[KEPT])


def kept_by_person(lead: Lead) -> bool:
    """A lead the person kept in the preview or brought in their own list (not one the search found)."""
    return KEPT in (lead.fit_reasons or []) or lead.source == "preview"


# Words that say nothing about what kind of company an exclusion means.
EXCLUSION_STOP = frozenset("""a an and or the of for with without in on at to by from any all no not non than less
more fewer under over who that which whose their our us we is are be been being companies company businesses
business firms firm organizations organisations organization organisation orgs org people person persons team
teams like such as e g eg etc other others competitor competitors competing current existing customer customers
client clients own anyone based small large big mid sized size employees employee staff headcount revenue
type types kind kinds sort only also just very really including include includes e.g i.e""".split())


def _stem(word: str) -> str:
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def _words(text: str) -> list[str]:
    return [_stem(w) for w in re.findall(r"[a-z][a-z0-9]*", str(text or "").lower())]


def excluded_by(texts: list[str], exclusions: list[str]) -> str:
    """The exclusion one of `texts` (a company name, an industry) plainly falls under, or ''. Conservative:
    a short exclusion ("Agencies", "Marketing agencies") matches on its one significant word when it has
    only one; anything longer needs two of its significant words in the same text, so "Outbound and lead
    generation agencies (competitors)" catches "Lead Generation Hubs" but not "Northwind Lead Analytics"."""
    for exc in exclusions:
        plain = re.sub(r"\([^)]*\)", " ", str(exc or ""))           # "(competitors)" explains, it doesn't name
        sig = {w for w in _words(plain) if w not in EXCLUSION_STOP and len(w) > 2}
        if not sig:
            continue
        need = 1 if len(sig) == 1 and len(plain.split()) <= 2 else 2
        if need == 1 and len(next(iter(sig))) < 4:
            continue
        for text in texts:
            if len(sig & set(_words(text))) >= need:
                return str(exc).strip()
    return ""


def exclusion_hit(lead: Lead, exclusions: list[str]) -> str:
    """Why a lead the person kept must not be contacted after all: its company matches one of the agent's own
    exclusions ('' when it does not)."""
    if not exclusions:
        return ""
    texts = [lead.company_name, str((lead.company_info or {}).get("industry") or "")]
    hit = excluded_by([t for t in texts if t.strip()], exclusions)
    return f"{EXCLUDED_PREFIX}: {hit}" if hit else ""


SEED_LEADS = "seed_leads.jsonl"


def seed_list(campaign_dir: Path) -> list[dict]:
    """The person's own list (the wizard's CSV source): one lead per line, in the preview lead shape."""
    path = Path(campaign_dir) / SEED_LEADS
    if not path.exists():
        return []
    out = []
    for line in path.read_text().splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def seed_preview(ap, name: str, spec: dict) -> int:
    """Put the kept preview leads first in the list, once. Suppressed people, people already in this or
    another campaign, and people also rejected are left out."""
    from gtm.approvals import record_lead_decision
    from gtm.listbuilder import Suppression
    from gtm.schemas import BusinessBrain, GeneralICP
    cdir = _cdir(ap.store.dir, name)
    st = state(cdir)
    if st.get("preview_seeded"):
        return 0
    kept = [(p, True) for p in _preview(spec)[0]] + [(p, False) for p in seed_list(cdir)]
    blocked = never_contact(cdir)
    exclusions = person_icp(spec)["exclusions"]
    try:
        excluded = ap.store.load("general_icp", GeneralICP).excluded_domains
    except FileNotFoundError:
        excluded = []
    try:
        site = [ap.store.load("brain", BusinessBrain).website]
    except FileNotFoundError:
        site = []
    sup = Suppression.load(ap.pipe.settings.data_dir / "suppression.txt", ap.store.dir / "suppression.txt",
                           extra_domains=[*excluded, *site])
    store = LeadStore(cdir)
    leads = store.load()
    known: set[str] = set()
    for d in (ap.store.dir / "campaigns").iterdir():
        if d.is_dir():
            for x in (leads if d == cdir else LeadStore(d).load()):
                known |= lead_keys(x) | {x.key}
    added, excluded = [], []
    for p, from_apollo in kept:
        lead = _lead_from_preview(p, apollo=from_apollo)
        ids = lead_keys(lead) | {lead.key}
        if ids & known or ids & set(blocked) or sup.blocks(lead) or not (lead.first_name and
                                                                         (lead.company_domain or lead.linkedin_url or lead.email)):
            continue
        known |= ids
        why = exclusion_hit(lead, exclusions)
        if why:                                     # the agent's own exclusions win over the keyword preview
            lead.reject(why[:300])
            excluded.append(lead)
            continue
        added.append(lead)
        record_lead_decision(cdir, lead, lead_keys(lead), "approved", by="preview")
    if added or excluded:
        store.save([*added, *excluded, *leads])
    save_state(cdir, {**state(cdir), "preview_seeded": now(), "preview_added": len(added)})
    if added:
        ap.report.actions.append(f"{name}: {len(added)} leads you kept in the preview start the list")
        ap._emit("agent.preview_seeded", name, added=len(added), kept=len(kept))
    if excluded:
        _excluded_note(ap, name, excluded)
    return len(added)


def _excluded_note(ap, name: str, leads: list[Lead]) -> None:
    n = len(leads)
    ap.report.actions.append(f"{name}: left out {n} kept lead{'s' if n != 1 else ''} that match your exclusions")
    activity(_cdir(ap.store.dir, name), "leads_excluded",
             f"{n} lead{'s' if n != 1 else ''} left out: {'they match' if n != 1 else 'it matches'} your exclusions",
             "; ".join(f"{x.company_name or x.company_domain} ({x.reject_reason[len(EXCLUDED_PREFIX) + 2:]})"
                       for x in leads[:5]))
    ap._emit("agent.leads_excluded", name, count=n)


def _sync_brief(ap, name: str, spec: dict) -> None:
    from gtm.operator import LaunchRecord
    cdir = _cdir(ap.store.dir, name)
    try:
        brief = ap.store.read_brief(name)
    except FileNotFoundError:
        return
    want = dict(brief)
    want["cta_type"] = cta_for(spec)
    boxes = senders(spec)["mailboxes"]
    if boxes and not LaunchRecord(cdir).load().get("campaign_id"):
        want["sender_emails"] = boxes                  # [] keeps today's choice (all, or the picked inboxes)
    if want != brief:
        (cdir / "brief.yaml").write_text(json.dumps(want, indent=2))


def _drop_blocked(ap, name: str, spec: dict | None = None) -> None:
    """People the person rejected never get a touch: leave them out of the list (unless already contacted).
    So are people they kept (or listed) whose company plainly matches one of the agent's exclusions."""
    from gtm.approvals import lead_approvals
    cdir = _cdir(ap.store.dir, name)
    gate = ContactGate(cdir)
    decisions = lead_approvals(cdir)
    exclusions = person_icp(spec if spec is not None else (load(cdir) or {}))["exclusions"]
    store = LeadStore(cdir)
    leads, dropped, excluded = store.load(), 0, []
    for lead in leads:
        if lead.status in ("rejected", "uploaded"):
            continue
        why = ""
        if lead_keys(lead) & set(gate.blocked):
            why = gate.why_not(lead)
        elif (decisions.get(lead.key) or {}).get("status") == "rejected":
            r = decisions[lead.key].get("reason") or ""
            why = f"{DROPPED_PREFIX} in approvals" + (f": {r}" if r else "")
        elif kept_by_person(lead) and (hit := exclusion_hit(lead, exclusions)):
            lead.reject(hit[:300])
            excluded.append(lead)
            continue
        if why:
            lead.reject(why[:300])
            dropped += 1
    if dropped or excluded:
        store.save(leads)
    if dropped:
        ap.report.actions.append(f"{name}: left out {dropped} people you rejected")
    if excluded:
        _excluded_note(ap, name, excluded)


def _ask_for_leads(ap, name: str) -> None:
    """check_each_lead: every lead that fits waits in approvals before anyone contacts it."""
    from gtm.approvals import lead_approvals, request_lead_approvals
    cdir = _cdir(ap.store.dir, name)
    leads = [x for x in LeadStore(cdir).load() if x.status in ("qualified", "researched")]
    new = request_lead_approvals(cdir, leads, {x.key: sorted(lead_keys(x)) for x in leads})
    waiting = sum(1 for r in lead_approvals(cdir).values() if r.get("status") == "pending")
    if new:
        ap._emit("agent.leads_to_check", name, new=new, waiting=waiting)
    if waiting:
        ap.report.waiting.append(f"{name}: a person to check {waiting} new lead{'s' if waiting != 1 else ''} "
                                 "before they are contacted")


def _platform(ap, name: str, spec: dict) -> None:
    """Paused: pause the email platform's campaign (once). Running again: start it again, unless the
    Guardian paused it (only a person restarts that)."""
    from gtm.operator import LaunchRecord
    cdir = _cdir(ap.store.dir, name)
    record = LaunchRecord(cdir)
    rec = record.load()
    sender = ap._sender()
    if not rec.get("campaign_id") or sender is None:
        return
    if paused(cdir) and not rec.get("agent_paused"):
        sender.pause(rec["campaign_id"])
        record.save({**rec, "agent_paused": now()})
        ap.report.actions.append(f"{name}: email sending paused, as you paused the agent")
        ap._emit("agent.paused", name, campaign_id=rec["campaign_id"])
    elif not paused(cdir) and rec.get("agent_paused"):
        rec = {k: v for k, v in rec.items() if k != "agent_paused"}
        if not rec.get("paused_reason") and (rec.get("status") == "active" or rec.get("platform_active")):
            sender.activate(rec["campaign_id"])
            ap.report.actions.append(f"{name}: email sending started again")
        record.save(rec)
        ap._emit("agent.resumed", name, campaign_id=rec["campaign_id"])


def platforms(ap) -> None:
    """Pause or restart agents' email campaigns, before anything else in the run sends."""
    for name in ap.campaigns():
        cdir = _cdir(ap.store.dir, name)
        spec = load(cdir)
        if spec is None:
            continue
        try:
            _platform(ap, name, spec)
        except Exception as exc:  # noqa: BLE001 - one agent must not stop the others
            log.exception("Pausing or restarting %s failed", name)
            ap.report.errors.append(f"{name}: pausing or restarting the email campaign: {exc}"[:300])


def sync(ap) -> None:
    """Each run, for every agent: the brief in step with agent.json, the kept preview leads seeded, rejected
    people left out, leads to check sent to approvals, and paused agents reported as such."""
    for name in ap.campaigns():
        cdir = _cdir(ap.store.dir, name)
        spec = load(cdir)
        if spec is None:
            continue
        try:
            cs = ap._campaign(name)
            if take_requests(ap, name, cs):
                ap._put(name, cs)
            _sync_brief(ap, name, spec)
            seed_preview(ap, name, spec)
            _drop_blocked(ap, name, spec)
            if settings(spec)["check_each_lead"]:
                _ask_for_leads(ap, name)
            if paused(cdir):
                ap.report.waiting.append(f"{name}: {PAUSED_WAIT}")
            if not sourcing_on(cdir):
                ap.report.waiting.append(f"{name}: {SOURCING_OFF}")
        except Exception as exc:  # noqa: BLE001
            log.exception("Agent set-up for %s failed", name)
            ap.report.errors.append(f"{name}: agent set-up: {type(exc).__name__}: {exc}"[:300])


# --------------------------------------------------------------------------- what each agent waits for
WAITING_MAX = 6


def waiting_for(ap, name: str) -> list[str]:
    """The reasons this agent waits, in the run report's own words: first what every agent waits for (out of
    AI credit, a spending limit), then its own lines ("<name>: ..." without the name) and lines that name it.
    Deduplicated, at most WAITING_MAX."""
    own_prefix = f"{name}: "
    names_it = re.compile(rf"(?<![\w-]){re.escape(name)}(?![\w-])")
    shared = list(getattr(ap, "shared_waiting", []) or [])
    out = list(shared)
    for line in dict.fromkeys(ap.report.waiting):
        if line in shared:
            continue
        if line.startswith(own_prefix):
            out.append(line[len(own_prefix):])
        elif names_it.search(line):
            out.append(line)
    return list(dict.fromkeys(x.strip() for x in out if x and x.strip()))[:WAITING_MAX]


def write_waiting(ap) -> None:
    """Each run, every agent's agent_state.json gets `waiting` (what it waits for now, [] when nothing) and
    `waiting_at`, for the app to show; the file's other keys are kept."""
    for name in ap.campaigns():
        cdir = _cdir(ap.store.dir, name)
        if not is_agent(cdir):
            continue
        try:
            save_state(cdir, {**state(cdir), "waiting": waiting_for(ap, name), "waiting_at": now()})
        except Exception as exc:  # noqa: BLE001 - the page's note must never stop a run
            log.warning("Could not write what %s waits for: %s", name, exc)


# --------------------------------------------------------------------------- activity.jsonl
def activity(campaign_dir: Path, kind: str, title: str, detail: str = "", count: int | None = None,
             at: str | None = None) -> None:
    """Append one line to the agent's activity feed (the app shows the newest), keeping the last 500."""
    path = Path(campaign_dir) / ACTIVITY
    if not Path(campaign_dir).exists():
        return
    row = {"at": at or now(), "kind": kind, "title": title[:200], "detail": detail[:500]}
    if count is not None:
        row["count"] = int(count)
    lines = jsonl_lines(path.read_text()) if path.exists() else []
    lines = [*lines, json.dumps(row)][-ACTIVITY_KEEP:]
    tmp = path.with_suffix(".tmp")
    tmp.write_text("".join(x + "\n" for x in lines))
    os.replace(tmp, path)


def campaign_activity(ap, name: str, kind: str, title: str, detail: str = "", count: int | None = None) -> None:
    try:
        activity(_cdir(ap.store.dir, name), kind, title, detail, count)
    except Exception as exc:  # noqa: BLE001 - the feed must never stop the work it describes
        log.warning("Could not write activity for %s: %s", name, exc)


def _activity_rows(campaign_dir: Path) -> list[dict]:
    """The whole feed: the engine's activity.jsonl and the app's activity_app.jsonl, oldest first. Each file
    has one writer (the engine pushes whole files, so a shared file would lose the app's lines)."""
    out = []
    for fname in (ACTIVITY, ACTIVITY_APP):
        path = Path(campaign_dir) / fname
        for line in jsonl_lines(path.read_text()) if path.exists() else []:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if isinstance(r, dict):
                out.append(r)
    return sorted(out, key=lambda r: str(r.get("at") or ""))


# --------------------------------------------------------------------------- requests.json
def _items(data) -> list:
    if isinstance(data, dict):
        data = data.get("items")
    return [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []


def _request_id(item: dict) -> str:
    rid = str(item.get("id") or "").strip()
    return rid or "req-" + hashlib.sha1(json.dumps(item, sort_keys=True).encode()).hexdigest()[:12]


def take_requests(ap, name: str, cs) -> int:
    """Open requests from the agent's chat (campaigns/<c>/requests.json, written only by the app) handed to
    the sub-agents: rewrite_copy -> the Copywriter rewrites with the feedback, rebuild_icp -> the target is
    written again, source_more -> the list grows again. A request is open while its id is not in
    requests_done.json, where the engine records {"<id>": {"done_at", "result"}}; requests.json itself is
    never rewritten. Each one done gets a line in the activity feed."""
    cdir = _cdir(ap.store.dir, name)
    items = _items(_read(cdir / REQUESTS, {}))
    done_path = cdir / REQUESTS_DONE
    done_map = _read(done_path, {})
    done_map = done_map if isinstance(done_map, dict) else {}
    done = 0
    for item in items:
        rid = _request_id(item)
        if rid in done_map:
            continue
        kind, feedback = str(item.get("kind") or ""), str(item.get("feedback") or "").strip()
        if kind == "rewrite_copy":
            cs.pending_copy = "; ".join(x for x in (cs.pending_copy, feedback or "rewrite the messages") if x)
            title = "Rewriting the messages as you asked"
        elif kind == "rebuild_icp":
            cs.pending_target = "; ".join(x for x in (cs.pending_target, feedback or "rebuild the target") if x)
            title = "Rebuilding the target as you asked"
        elif kind == "source_more":
            leads = LeadStore(cdir)
            leads.save_state({**leads.state(), "exhausted": False})
            try:
                n = max(0, int(item.get("n") or 0))
            except (TypeError, ValueError):
                n = 0
            # Asked for n more: keep building until the list holds n more people than now (one batch
            # without a number, as before).
            target = lead_total(cdir) + n if n else None
            save_state(cdir, {**state(cdir), "source_more": now(), "source_more_target": target})
            cs.list_done, cs.stop_reason, cs.retired = False, "", False
            title = "Looking for more leads as you asked"
        else:
            done_map[rid] = {"done_at": now(), "result": "unknown request"}
            done += 1
            continue
        done_map[rid] = {"done_at": now(), "result": title}
        activity(cdir, "instruction_applied", title, feedback)
        done += 1
    if done:
        _write(done_path, done_map)
    return done


def source_more(campaign_dir: Path) -> bool:
    return bool(state(campaign_dir).get("source_more"))


def lead_total(campaign_dir: Path) -> int:
    """People on the agent's list (everyone found, less the ones turned away)."""
    counts = LeadStore(campaign_dir).counts()
    return sum(v for k, v in counts.items() if k != "rejected")


def sourced(campaign_dir: Path, added: int = 0) -> None:
    """A list step ran after a source_more request. The request is served once the list reached the number
    asked for, or a step found nobody new (the search ran dry); until then the list keeps growing."""
    st = state(campaign_dir)
    if not st.get("source_more"):
        return
    target = st.get("source_more_target")
    if isinstance(target, int) and added > 0 and lead_total(campaign_dir) < target:
        return
    st.pop("source_more", None)
    st.pop("source_more_target", None)
    save_state(campaign_dir, st)


def source_more_left(campaign_dir: Path) -> int:
    """How many more people the open request still wants (0 without a number)."""
    st = state(campaign_dir)
    target = st.get("source_more_target")
    if not st.get("source_more") or not isinstance(target, int):
        return 0
    return max(0, target - lead_total(campaign_dir))


# --------------------------------------------------------------------------- suggestions.json
def suggest(campaign_dir: Path, kind: str, title: str, detail: str, action: dict) -> bool:
    """Propose one action to the person. One per kind: never a second open one, and never again once the
    person dismissed it; one they applied frees its kind. The person's decisions come from
    suggestions_state.json (written only by the app); suggestions.json is the engine's list of proposals.
    Returns True when it was added."""
    path = Path(campaign_dir) / SUGGESTIONS
    items = _items(_read(path, {}))
    if any(i.get("kind") == kind and suggestion_status(campaign_dir, i) in ("open", "dismissed") for i in items):
        return False
    sid = f"{kind}-{hashlib.sha1((kind + now()).encode()).hexdigest()[:8]}"
    items.append({"id": sid, "kind": kind, "title": title[:160], "detail": detail[:400], "action": action,
                  "created_at": now(), "status": "open"})
    _write(path, {"items": items})
    activity(campaign_dir, "suggestion", title, detail)
    return True


def suggestion_status(campaign_dir: Path, item: dict) -> str:
    """open, applied or dismissed: the person's decision in suggestions_state.json wins."""
    decisions = _read(Path(campaign_dir) / SUGGESTIONS_STATE, {})
    d = decisions.get(str(item.get("id") or "")) if isinstance(decisions, dict) else None
    if isinstance(d, dict) and d.get("status") in ("applied", "dismissed"):
        return d["status"]
    return str(item.get("status") or "open")


def review(ap) -> None:
    """At the end of a run, for every campaign: the copy and the problems of this run in the activity feed,
    and for each agent, the actions that would move it on (suggestions.json)."""
    for name in ap.campaigns():
        cdir = _cdir(ap.store.dir, name)
        try:
            _copy_events(ap, name, cdir)
            for e in ap.report.errors:
                if e.startswith(f"{name}:"):
                    activity(cdir, "error", "Something went wrong", e[len(name) + 1:].strip())
            if load(cdir) is not None:
                _review_one(ap, name, cdir)
        except Exception as exc:  # noqa: BLE001 - the feed and suggestions must never stop a run
            log.warning("Activity or suggestions for %s failed: %s", name, exc)


def _copy_marks(ap, name: str, cdir: Path) -> dict:
    from gtm.linkedin import load_copy
    li = load_copy(cdir)
    seq = (ap.store.versions("sequence", name) or [0])[-1]
    return {"emails": seq, "emails_approved": seq if seq and ap.store.is_approved("sequence", name) else 0,
            "linkedin": int(li.get("version") or 0),
            "linkedin_approved": int(li.get("version") or 0) if li.get("approved") else 0}


def _copy_events(ap, name: str, cdir: Path) -> None:
    """copy_written / copy_approved when the emails or LinkedIn messages got a new version or an approval.
    The marks live in stats.json; a campaign seen for the first time records them without a line."""
    path = cdir / STATS
    old = _read(path, None)
    marks = _copy_marks(ap, name, cdir)
    prev = old.get("copy") if isinstance(old, dict) else None
    if prev is None:                         # first seen: an agent starts from nothing, a campaign quietly
        prev = {} if is_agent(cdir) else marks
    for key, label in (("emails", "emails"), ("linkedin", "LinkedIn messages")):
        if marks[key] and marks[key] != prev.get(key):
            activity(cdir, "copy_written", f"New {label} written (v{marks[key]})")
        if marks[f"{key}_approved"] and marks[f"{key}_approved"] != prev.get(f"{key}_approved"):
            activity(cdir, "copy_approved", f"The {label} were approved (v{marks[f'{key}_approved']})")
    if cdir.exists():
        _write(path, {**(old if isinstance(old, dict) else {}), "copy": marks})


def _review_one(ap, name: str, cdir: Path) -> None:
    from gtm.linkedin import load_copy
    cs = ap._campaign(name)
    waiting = (cs.waiting_for or "").lower()
    page = f"/gtm-engine/agents/{name}"
    counts = LeadStore(cdir).counts()
    if "email account" in waiting or "linkedin account" in waiting or "sending inboxes" in waiting:
        suggest(cdir, "connect_sender", "Connect a sender", "The agent has people ready but nothing to send from.",
                {"type": "link", "href": "/gtm-engine/settings"})
    if "approve the emails" in waiting or "approve the linkedin messages" in waiting:
        suggest(cdir, "approve_copy", "Approve the messages", "The messages are written and wait for your check.",
                {"type": "link", "href": f"{page}?tab=campaign"})
    copy_ready = ap.store.is_approved("sequence", name) or bool(load_copy(cdir).get("approved"))
    if paused(cdir) and copy_ready and (counts.get("researched") or counts.get("qualified")):
        n = counts.get("researched", 0) + counts.get("qualified", 0)
        suggest(cdir, "start_outreach", "Start outreach", f"{n} leads and the messages are ready.",
                {"type": "apply", "patch": {"outreach": "on"}})
    if cs.stop_reason and ("low yield" in cs.stop_reason or "segment check" in cs.stop_reason):
        suggest(cdir, "change_icp", "Change who the agent looks for", cs.stop_reason,
                {"type": "link", "href": f"{page}?tab=settings"})
    elif cs.list_done or "search is exhausted" in waiting or "list stopped growing" in waiting:
        suggest(cdir, "add_leads", "Find more leads", "The search ran out of people who match the target.",
                {"type": "instruction", "text": "Widen the search a little to find more people like these."})
    if cs.verdict and "retarget" in cs.verdict:
        suggest(cdir, "change_icp", "Change who the agent looks for", cs.verdict,
                {"type": "link", "href": f"{page}?tab=settings"})
    elif cs.verdict and "iterate_copy" in cs.verdict:
        suggest(cdir, "change_copy", "Try different messages", cs.verdict,
                {"type": "instruction", "text": "Try a different opening in the messages."})


# --------------------------------------------------------------------------- stats.json
def _day(value) -> str:
    v = str(value or "")
    return v[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", v) else ""


def _counts(client_dir: Path, name: str, meetings_book: list | None = None) -> dict:
    """Every dated event of the campaign, as {kind: Counter(date -> n)}, plus who was contacted."""
    from collections import Counter
    from gtm.operator import LaunchRecord
    from gtm.sequence import present as has_tree
    cdir = _cdir(client_dir, name)
    leads = LeadStore(cdir).load()
    ev = {k: Counter() for k in ("leads_found", "invites_sent", "messages_sent", "emails_sent", "replied",
                                 "interested", "meetings")}
    contacted: set[str] = set()
    tree = has_tree(cdir)
    for email, row in (_read(cdir / "sequence_state.json", {}) or {}).items():
        if not isinstance(row, dict):
            continue
        if row.get("emailed_before"):
            contacted.add(str(email).lower())
        for h in row.get("history") or []:
            if isinstance(h, dict) and h.get("action") in TOUCHES:
                contacted.add(str(email).lower())
                key = {"email": "emails_sent", "invite": "invites_sent", "message": "messages_sent"}[h["action"]]
                ev[key][_day(h.get("at"))] += 1
    li = _read(cdir / "linkedin_state.json", {}) or {}
    accepted = 0
    for email, row in li.items() if isinstance(li, dict) else []:
        if not isinstance(row, dict):
            continue
        if row.get("invited_at") or row.get("messaged_at"):
            contacted.add(str(email).lower())
        if row.get("accepted_at") and not row.get("first_degree"):
            accepted += 1
        if not row.get("sequence"):                 # tree steps are counted from their history above
            ev["invites_sent"][_day(row.get("invited_at"))] += bool(row.get("invited_at"))
            for f in ("messaged_at", "followed_up_at"):
                ev["messages_sent"][_day(row.get(f))] += bool(row.get(f))
    rec = LaunchRecord(cdir).load()
    if not tree and rec.get("campaign_id") and rec.get("status") == "active":
        for x in leads:
            if x.status == "uploaded" and x.email:
                contacted.add(x.email.lower())
                ev["emails_sent"][_day(x.updated_at)] += 1
    replied, interested = set(), set()
    path = cdir / "replies.jsonl"
    for line in jsonl_lines(path.read_text()) if path.exists() else []:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        cat = str(r.get("category") or "") if isinstance(r, dict) else ""
        if not cat or cat in NOT_A_PERSON or cat.startswith(("follow_up", "meeting")) or r.get("status") == "followup":
            continue
        who = str(r.get("lead_email") or r.get("from") or "").lower()
        if who not in replied:
            ev["replied"][_day(r.get("at"))] += 1
        replied.add(who)
        if cat == "interested" and who not in interested:
            interested.add(who)
            ev["interested"][_day(r.get("at"))] += 1
    for m in meetings_book or []:
        if isinstance(m, dict) and m.get("campaign") == name:
            ev["meetings"][_day(m.get("booked_at"))] += 1
    for r in _activity_rows(cdir):
        if r.get("kind") == "leads_found":
            ev["leads_found"][_day(r.get("at"))] += int(r.get("count") or 0)
    return {"ev": ev, "contacted": contacted, "accepted": accepted, "replied": replied,
            "interested": interested, "leads": leads}


def stats(client_dir: Path, name: str, meetings: list | None = None, at=None) -> dict:
    """The Agents list's and agent page's numbers for one campaign, from its files only."""
    from datetime import datetime, timedelta, timezone
    if meetings is None:
        book = _read(Path(client_dir) / "meetings.json", {})
        meetings = book.get("meetings", []) if isinstance(book, dict) else []
    c = _counts(client_dir, name, meetings)
    ev, leads = c["ev"], c["leads"]
    today = (at or datetime.now(timezone.utc)).date()
    days = [(today - timedelta(days=i)).isoformat() for i in range(DAILY_DAYS - 1, -1, -1)]
    daily = [{"date": d, **{k: int(ev[k].get(d, 0)) for k in ev}} for d in days]
    return {"found": len(leads), "contacted": len(c["contacted"]),
            "total_leads": sum(1 for x in leads if x.status not in ("rejected", "no_email")),
            "accepted": c["accepted"], "replied": len(c["replied"]), "interested": len(c["interested"]),
            "meetings": sum(ev["meetings"].values()),
            "totals": {"invites_sent": sum(ev["invites_sent"].values()),
                       "messages_sent": sum(ev["messages_sent"].values()),
                       "emails_sent": sum(ev["emails_sent"].values())},
            "daily": daily, **({"signals": sig} if (sig := _signals(client_dir, name)) else {}),
            "updated_at": now()}


def _signals(client_dir: Path, name: str) -> dict:
    """{group: {found, added, last_at}} from the Signal Scout's state (empty when the agent has none)."""
    from gtm.signals import totals
    return totals(_cdir(client_dir, name))


FEED = (("invites_sent", "invites_sent", "LinkedIn invitation{s} sent"),
        ("messages_sent", "messages_sent", "LinkedIn message{s} sent"),
        ("emails_sent", "emails_sent", "email{s} sent"),
        ("replied", "replied", "new repl{ies}"), ("interested", "interested", "interested lead{s}"),
        ("meetings", "meeting_booked", "meeting{s} booked"))


def _feed(cdir: Path, old: dict, new: dict) -> None:
    """What changed since the last run, as lines in the activity feed."""
    for key, kind, label in FEED:
        before = (old.get("totals") or {}).get(key, old.get(key, 0)) if key.endswith("_sent") else old.get(key, 0)
        after = new["totals"][key] if key.endswith("_sent") else new.get(key, 0)
        n = int(after or 0) - int(before or 0)
        if n > 0:
            word = label.replace("{s}", "" if n == 1 else "s").replace("{ies}", "y" if n == 1 else "ies")
            activity(cdir, kind, f"{n} {word}", count=n)


def write_stats(client_dir: Path, names: list[str]) -> None:
    """stats.json for every campaign, and the activity lines for what moved since the last run. A campaign
    seen for the first time starts from what it already has (no flood of old events), except an agent."""
    book = _read(Path(client_dir) / "meetings.json", {})
    meetings = book.get("meetings", []) if isinstance(book, dict) else []
    for name in names:
        cdir = _cdir(client_dir, name)
        try:
            path = cdir / STATS
            new = stats(client_dir, name, meetings)
            old = _read(path, None)
            old = old if isinstance(old, dict) else {}
            if "updated_at" in old or is_agent(cdir):      # first numbers of a campaign: no flood of old events
                _feed(cdir, old, new)
            if "copy" in old:
                new["copy"] = old["copy"]
            _write(path, new)
        except Exception as exc:  # noqa: BLE001 - numbers for the page must never stop a run
            log.warning("Could not write stats for %s: %s", name, exc)
