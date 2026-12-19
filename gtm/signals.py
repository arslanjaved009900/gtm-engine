"""Signal Scout: an agent finds its leads from LinkedIn intent signals, once a day, through the workspace's
connected LinkedIn account(s) (Unipile v2, gtm/providers/unipile.py).

Who runs: agents (campaigns/<c>/agent.json) whose source is "signals" or whose `signals` lists are not empty,
with `sourcing` on, an approved campaign target, and room in their lead runway. It runs inside the normal
autopilot run, before list building, at most once a day per agent. It never sends anything.

The five groups (agent.json "signals", written by the app; at most 15 items in all):

- keywords: POST /linkedin/search/posts {keywords, sort_by DATE, date_posted PAST_WEEK} (5 posts) -> for each
  post GET /posts/{id}/comments and /posts/{id}/reactions (2 pages each at most) -> the people who commented
  or reacted, and the post's author.
- competitors: the company page (POST /linkedin/search/companies, remembered) -> its posts
  (GET /users/{company id}/posts) -> comments and reactions, leaving out the competitor's own employees.
- experts: the person (GET /users/{public id} for a profile URL, else POST /linkedin/search/people,
  remembered) -> their posts (GET /users/{id}/posts) -> comments and reactions.
- hiring_roles: POST /linkedin/search/jobs {keywords role, ICP locations, newest, past week} -> the hiring
  companies -> POST /linkedin/search/people {advanced_keywords.title from the ICP titles, current_company}.
- job_changes: POST /linkedin/sales-navigator/search/people {changed_jobs, current_job_title}. The classic
  people search has no such filter, so an account without Sales Navigator records the group as unavailable.

Every person found goes through, in order and as cheaply as possible: a pre-filter in code (company pages,
title and seniority words, locations, exclusions), dedupe against every campaign's leads, the suppression
list and the people the client rejected (never_contact), a profile read for the survivors (current title,
company and its size), the same checks again, and the existing Qualifier. Fits become leads with source
"signal" and a `signal` ({group, text, url, at, action, topic, by}); an agent that sends email has their
email looked up through the existing enrichers; a LinkedIn-only agent needs none.

Budget: every Unipile call (a search, a post list, one page of reactions or comments) counts against the
LinkedIn account's daily search budget in linkedin/state.json (30 a day by default, `daily_searches` in
linkedin/accounts.json), shared by every agent on the account; profile reads have their own budget
(`daily_profile_reads`). Unipile's rate limiter (429) ends the account's work for the run; LinkedIn pushing
back pauses the account (searches only, for its search limit), like the LinkedIn channel does.

Files (written here, read by the app):
- campaigns/<c>/signals_state.json: {"last_run", "searches_today": {date, count}, "cursors": {...},
  "unavailable": {group: reason}, "totals": {group: {found, added, last_at}}, ...}
- campaigns/<c>/signals_found.jsonl (last 2000): {"at", "group", "signal", "url", "person": {name, title,
  company, linkedin_url}, "fit", "status": "added" | "skipped", "reason"}
- stats.json "signals" (gtm/agentspec.py reads the totals) and activity.jsonl lines.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from gtm.leads import Lead, LeadStore, jsonl_lines
from gtm.providers.unipile import (Disconnected, InviteLimit, NotFound, PushBack, Throttled, Unipile, UnipileError,
                                   company_logo, page, profile_photo, public_identifier)

log = logging.getLogger(__name__)

GROUPS = ("keywords", "competitors", "experts", "hiring_roles", "job_changes")
LABELS = {"keywords": "keyword engagement", "competitors": "competitor engagement",
          "experts": "expert engagement", "hiring_roles": "hiring", "job_changes": "job change"}
MAX_ITEMS = 15                    # the wizard's cap; older agents may have more: all are read and rotated
STATE = "signals_state.json"
FOUND = "signals_found.jsonl"
FOUND_KEEP = 2000
POSTS_PER_ITEM = 5                # newest posts per keyword, competitor or expert per run
PAGES_PER_POST = 2                # pages of comments, and of reactions, per post
PAGE_SIZE = 50
JOBS_PER_SEARCH = 25
COMPANIES_PER_ROLE = 3            # hiring companies looked into per role per run
ITEMS_PER_RUN = {"keywords": 2, "competitors": 1, "experts": 1, "hiring_roles": 2, "job_changes": 1}
MIN_GROUP_CALLS = 2
MAX_PROFILES_PER_RUN = 15
MAX_ADDED_PER_RUN = 25
SEEN_KEEP = 3000
SEEN_POSTS_KEEP = 300
PENDING_KEEP = 20
BACKLOG_KEEP = 100
STRENGTH = {"commented": 0, "hiring": 1, "changed_jobs": 1, "posted": 2, "reacted": 3}
JOB_CHANGES_UNAVAILABLE = ("not available on this account: LinkedIn's job-change filter is only in Sales "
                           "Navigator, and the connected LinkedIn account does not have it")
JUNK = ("student", "intern", "internship", "retired", "open to work", "looking for new", "seeking new",
        "job seeker", "seeking opportunities")
STOP = {"of", "and", "the", "for", "to", "in", "at", "a", "an", "&"}
ALIASES = {"vp": ("vp", "vice president", "svp", "evp"), "ceo": ("ceo", "chief executive"),
           "cfo": ("cfo", "chief financial"), "cto": ("cto", "chief technology"), "coo": ("coo", "chief operating"),
           "cmo": ("cmo", "chief marketing"), "cro": ("cro", "chief revenue"), "founder": ("founder", "cofounder"),
           "md": ("md", "managing director"), "sr": ("sr", "senior"), "senior": ("senior", "sr")}
SENIORITY_WORDS = {"c suite": ("ceo", "cfo", "cto", "coo", "cmo", "cro", "chief", "president"),
                   "c level": ("ceo", "cfo", "cto", "coo", "cmo", "cro", "chief", "president"),
                   "executive": ("ceo", "chief", "president", "executive"),
                   "owner": ("owner", "founder"), "founder": ("founder",), "partner": ("partner",),
                   "vp": ("vp",), "vice president": ("vp",), "director": ("director",), "head": ("head",),
                   "manager": ("manager",), "senior": ("senior",)}
LOCATION_ALIASES = {"united states": ("united states", "usa", "u.s.", "us", "america"),
                    "usa": ("united states", "usa", "us", "america"),
                    "united kingdom": ("united kingdom", "uk", "england", "scotland", "wales", "london"),
                    "uk": ("united kingdom", "uk", "england", "scotland", "wales", "london")}
US_STATES = ("alabama alaska arizona arkansas california colorado connecticut delaware florida georgia hawaii idaho "
             "illinois indiana iowa kansas kentucky louisiana maine maryland massachusetts michigan minnesota "
             "mississippi missouri montana nebraska nevada ohio oklahoma oregon pennsylvania tennessee texas utah "
             "vermont virginia washington wisconsin wyoming").split() + [
    "new hampshire", "new jersey", "new mexico", "new york", "north carolina", "north dakota", "rhode island",
    "south carolina", "south dakota", "west virginia", "district of columbia"]
UTC = timezone.utc


def now_iso(t: datetime) -> str:
    return t.astimezone(UTC).isoformat(timespec="seconds")


# --------------------------------------------------------------------------- agent.json
def configured(spec: dict | None) -> dict[str, list[str]]:
    """agent.json "signals": clean, de-duplicated items per group. All are kept (agents made before the app's
    cap of MAX_ITEMS may have more); each run takes a few per group in turn, within the day's budget."""
    raw = (spec or {}).get("signals")
    raw = raw if isinstance(raw, dict) else {}
    out = {}
    for g in GROUPS:
        value = raw.get(g)
        value = [value] if isinstance(value, str) else value if isinstance(value, list) else []
        items = list(dict.fromkeys(str(x).strip() for x in value if str(x).strip()))
        if items:
            out[g] = items
    return out


def groups_for(spec: dict | None) -> dict[str, list[str]]:
    """The groups the scout watches: agent.json "signals"; an agent whose source is "signals" but who listed
    nothing watches its ICP keywords."""
    groups = configured(spec)
    source = (spec or {}).get("source") if isinstance((spec or {}).get("source"), dict) else {}
    if not groups and source.get("kind") == "signals":
        from gtm.agentspec import person_icp
        words = person_icp(spec or {})["keywords"][:3]
        if words:
            groups = {"keywords": words}
    return groups


def uses_signals(campaign_dir: Path) -> bool:
    """An agent whose source is "signals" or whose signal lists are not empty (and that has something to watch)."""
    from gtm.agentspec import load
    spec = load(campaign_dir)
    return bool(spec) and bool(groups_for(spec))


def sends_email(campaign_dir: Path, spec: dict | None) -> bool:
    """Whether the agent emails its leads (then their email is looked up); False for LinkedIn only."""
    from gtm import sequence
    tree = sequence.load(campaign_dir)
    if tree is not None:
        return sequence.uses_email(tree)
    if str((spec or {}).get("channels") or "") == "linkedin":
        return False
    from gtm.linkedin import email_enabled
    return email_enabled(campaign_dir)


def _read(path: Path, default):
    try:
        data = json.loads(path.read_text()) if path.exists() else default
    except ValueError:
        log.warning("Ignoring unreadable %s", path)
        return default
    return data if isinstance(data, type(default)) else default


def _write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    os.replace(tmp, path)


def load_state(campaign_dir: Path) -> dict:
    st = _read(Path(campaign_dir) / STATE, {})
    st.setdefault("cursors", {})
    st.setdefault("unavailable", {})
    st.setdefault("totals", {})
    return st


def save_state(campaign_dir: Path, st: dict) -> None:
    _write(Path(campaign_dir) / STATE, st)


def append_found(campaign_dir: Path, rows: list[dict]) -> None:
    """Add rows to signals_found.jsonl, keeping the last FOUND_KEEP."""
    if not rows:
        return
    path = Path(campaign_dir) / FOUND
    lines = jsonl_lines(path.read_text()) if path.exists() else []
    lines = [*lines, *(json.dumps(r) for r in rows)][-FOUND_KEEP:]
    tmp = path.with_suffix(".tmp")
    tmp.write_text("".join(x + "\n" for x in lines))
    os.replace(tmp, path)


def totals(campaign_dir: Path) -> dict:
    """stats.json "signals": {group: {found, added, last_at}} (empty for an agent without signals)."""
    path = Path(campaign_dir) / STATE
    if not path.exists():
        return {}
    raw = load_state(campaign_dir).get("totals") or {}
    return {g: {"found": int(v.get("found") or 0), "added": int(v.get("added") or 0),
                "last_at": str(v.get("last_at") or "")} for g, v in raw.items() if isinstance(v, dict)}


def counts(client_dir: Path, since: datetime, until: datetime | None = None) -> dict:
    """People the Signal Scout checked and added in a window (all campaigns), per group and in total."""
    from gtm.linkedin import _at
    out = {"found": 0, "added": 0, "by_group": {}}
    for path in sorted(Path(client_dir).glob(f"campaigns/*/{FOUND}")):
        for line in jsonl_lines(path.read_text()):
            try:
                r = json.loads(line)
            except ValueError:
                continue
            t = _at(r.get("at")) if isinstance(r, dict) else None
            if t is None or t < since or (until is not None and t > until):
                continue
            g = out["by_group"].setdefault(str(r.get("group") or ""), {"found": 0, "added": 0})
            added = r.get("status") == "added"
            for d in (out, g):
                d["found"] += 1
                d["added"] += added
    return out


def summary(c: dict) -> str:
    """'Signals: 40 people checked, 12 added (7 keyword engagement, 5 hiring).' or ''."""
    if not c.get("found"):
        return ""
    parts = [f"{v['added']} {LABELS.get(g, g)}" for g, v in c["by_group"].items() if v["added"]]
    return f"Signals: {c['found']} people checked, {c['added']} added" + (f" ({', '.join(parts)})" if parts else "") + "."


# --------------------------------------------------------------------------- what the first message may say
def opener(signal: dict | None) -> str:
    """One plain, true sentence about the signal for the first touch, or ''. It only repeats facts the scout
    recorded (what the person did, the search topic, whose post, the job title), never what a post said."""
    if not isinstance(signal, dict):
        return ""
    action, topic, by = (str(signal.get(k) or "").strip() for k in ("action", "topic", "by"))
    group = str(signal.get("group") or "")
    about = group == "keywords" and topic
    if action == "commented":
        return f"Saw your comment on a post about {topic}." if about else \
            f"Saw your comment on {by}'s recent post." if by else "Saw your comment on a recent LinkedIn post."
    if action == "reacted":
        return f"Saw you reacted to a post about {topic}." if about else \
            f"Saw you reacted to {by}'s recent post." if by else ""
    if action == "posted":
        return f"Saw your recent post about {topic}." if topic else ""
    if action == "hiring":
        job = str(signal.get("job_title") or topic)
        return f"Saw that {by} is hiring for the {job} role." if by and job else ""
    if action == "changed_jobs":
        return f"Saw you recently started a new role at {by}." if by else "Saw you recently started a new role."
    return ""


def signal_line(lead: Lead) -> str:
    return opener(lead.signal)


# --------------------------------------------------------------------------- cheap checks in code
def _norm(text: str) -> str:
    return " " + re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip() + " "


def _has(hay: str, word: str) -> bool:
    return any(_norm(w) in hay for w in ALIASES.get(word, (word,)))


def title_match(text: str, titles: list[str], seniority: list[str]) -> bool:
    """The person's headline or title names one of the ICP's titles (every significant word of it) or one
    of its seniority levels. True when the ICP names neither."""
    if not titles and not seniority:
        return True
    hay = _norm(text)
    for t in titles:
        words = [w for w in _norm(t).split() if w not in STOP]
        if words and all(_has(hay, w) for w in words):
            return True
    for s in seniority:
        for w in SENIORITY_WORDS.get(_norm(s).strip().replace("_", " "), (_norm(s).strip(),)):
            if w and _has(hay, w):
                return True
    return False


def location_match(location: str, locations: list[str]) -> bool:
    """False only when the person's location is specific ("City, Region, Country") and names none of the ICP's
    locations; an unknown or vague location passes."""
    if not locations or not location or "," not in location:
        return True
    hay = _norm(location)
    for loc in locations:
        key = _norm(loc).strip()
        names = list(LOCATION_ALIASES.get(key, (key,)))
        if key in ("united states", "usa", "us"):
            names += US_STATES
        if any(_norm(n) in hay for n in names if n):
            return True
    return False


def _range(text: str) -> tuple[int, int] | None:
    from gtm.gates import _range as parse
    return parse(text)


def size_match(employees: str, ranges: list[str]) -> bool:
    wanted = [r for r in (_range(x) for x in ranges) if r]
    have = _range(employees)
    return not wanted or not have or any(have[0] <= hi and have[1] >= lo for lo, hi in wanted)


def prefilter(person: dict, icp: dict, exclude: list[str] = ()) -> str:
    """Why this person cannot fit, from what the list already says (no call, no model), or ''."""
    if person.get("type") == "organization":
        return "a company page"
    if person.get("self"):
        return "your own account"
    if not (person.get("id") or person.get("public_id")):
        return "no LinkedIn profile"
    text = " ".join(str(person.get(k) or "") for k in ("headline", "title", "company"))
    hay = _norm(text)
    for word in [*icp.get("exclusions", []), *exclude]:
        if word.strip() and _norm(word) in hay:
            return f"excluded: {word.strip()}"
    if any(_norm(j) in hay for j in JUNK):
        return "not in a buying role"
    if text.strip() and not title_match(text, icp.get("job_titles", []), icp.get("seniority", [])):
        return "title outside the target"
    if not location_match(str(person.get("location") or ""), icp.get("locations", [])):
        return "outside the target locations"
    if person.get("employees") and not size_match(person["employees"], icp.get("employee_ranges", [])):
        return f"company size outside the target ({person['employees']})"
    return ""


def split_headline(headline: str) -> tuple[str, str]:
    """'VP Sales at Acme' / 'VP Sales @ Acme' / 'VP Sales | Acme' -> (title, company)."""
    h = str(headline or "").strip()
    for sep in (" at ", " @ ", " | ", " - ", ", "):
        if sep in h:
            a, b = h.split(sep, 1)
            return a.strip(), re.split(r" [|•·] ", b.strip())[0].strip()
    return h, ""


# --------------------------------------------------------------------------- people from Unipile rows
def person_from(u: dict) -> dict | None:
    """A person from a reaction sender, comment author, post author or people-search result (read defensively:
    the spec gives these fields, LinkedIn may leave any of them out)."""
    if not isinstance(u, dict):
        return None
    spec = u.get("specifics") if isinstance(u.get("specifics"), dict) else {}
    pub = str(u.get("public_identifier") or "") or public_identifier(str(u.get("profile_url") or ""))
    first, last = str(u.get("first_name") or "").strip(), str(u.get("last_name") or "").strip()
    name = str(u.get("display_name") or "").strip() or f"{first} {last}".strip()
    distance = str(spec.get("network_distance") or u.get("network_distance") or "").upper()
    return {"id": str(u.get("id") or u.get("member_id") or spec.get("member_id") or ""), "public_id": pub,
            "name": name, "first_name": first, "last_name": last,
            "headline": str(u.get("headline") or u.get("description") or "").strip(),
            "location": str(u.get("location") or spec.get("location") or "").strip(),
            "profile_url": str(u.get("profile_url") or ""), "type": str(u.get("type") or "individual"),
            "photo_url": profile_photo(u),
            "self": distance == "SELF" or u.get("is_self") is True}


def with_profile(person: dict, prof: dict) -> dict:
    """The person with what their profile adds: names, location, current title, company and its size."""
    p = dict(person)
    if not isinstance(prof, dict):
        return p
    spec = prof.get("specifics") if isinstance(prof.get("specifics"), dict) else {}
    for k in ("first_name", "last_name"):
        p[k] = str(prof.get(k) or p.get(k) or "").strip()
    p["name"] = str(prof.get("display_name") or p.get("name") or "").strip()
    p["public_id"] = str(prof.get("public_identifier") or p.get("public_id") or "")
    p["id"] = str(prof.get("id") or p.get("id") or "")
    p["location"] = str(prof.get("location") or spec.get("location") or p.get("location") or "").strip()
    p["headline"] = str(prof.get("headline") or prof.get("description") or p.get("headline") or "").strip()
    if prof.get("profile_url"):
        p["profile_url"] = str(prof["profile_url"])
    p["photo_url"] = profile_photo(prof) or p.get("photo_url") or ""
    p["company_logo_url"] = company_logo(prof) or p.get("company_logo_url") or ""
    exp = spec.get("experience") if isinstance(spec.get("experience"), list) else prof.get("experience")
    jobs = [e for e in exp or [] if isinstance(e, dict)]
    current = next((e for e in jobs if not e.get("ended_on")), jobs[0] if jobs else None)
    if current:
        company = current.get("company") if isinstance(current.get("company"), dict) else {}
        p["title"] = str(current.get("job_title") or p.get("title") or "").strip()
        p["company"] = str(company.get("name") or p.get("company") or "").strip()
        hc = company.get("headcount_range") if isinstance(company.get("headcount_range"), dict) else {}
        if hc.get("from") is not None:
            lo, hi = hc.get("from"), hc.get("to")
            p["employees"] = f"{int(lo)}-{int(hi)}" if hi is not None else f"{int(lo)}+"
        inds = company.get("industries")
        if isinstance(inds, list) and inds:
            p["industry"] = str(inds[0])
    if spec.get("industry") and not p.get("industry"):
        p["industry"] = str(spec["industry"])
    return p


def lead_from(person: dict, signal: dict) -> Lead:
    title, company = person.get("title") or "", person.get("company") or ""
    if not title or not company:
        t, c = split_headline(person.get("headline") or "")
        title, company = title or t, company or c
    first, last = person.get("first_name") or "", person.get("last_name") or ""
    if not first and person.get("name"):
        first, _, last = str(person["name"]).partition(" ")
    pub = person.get("public_id") or ""
    url = person.get("profile_url") or ""
    if not public_identifier(url):
        url = f"https://www.linkedin.com/in/{pub or person.get('id')}"
    info = {k: v for k, v in (("employees", person.get("employees")), ("industry", person.get("industry")),
                              ("headline", person.get("headline"))) if v}
    return Lead(key=f"signal:{(pub or person.get('id') or '').lower()}", source="signal",
                source_id=str(person.get("id") or pub), first_name=first.strip(), last_name=last.strip(),
                title=title[:200], linkedin_url=url, location=person.get("location") or "",
                company_name=company[:200], company_info={k: str(v)[:200] for k, v in info.items()},
                photo_url=person.get("photo_url") or "", company_logo_url=person.get("company_logo_url") or "",
                signal={k: str(v) for k, v in signal.items() if v not in (None, "")})


# --------------------------------------------------------------------------- who we already know
@dataclass
class Known:
    """Everyone the scout must not add again: every campaign's leads, the people the client rejected, and
    the suppression list."""
    keys: dict[str, str] = field(default_factory=dict)     # identity key -> why
    suppression: object = None

    @classmethod
    def build(cls, client_dir: Path, suppression=None) -> "Known":
        from gtm.agentspec import lead_keys, never_contact
        known = cls(suppression=suppression)
        root = Path(client_dir) / "campaigns"
        for d in sorted(root.iterdir()) if root.exists() else []:
            if not d.is_dir():
                continue
            for k, why in never_contact(d).items():
                known.keys[k] = why
            for lead in LeadStore(d).load():
                why = f"already a lead in {d.name}"
                for k in lead_keys(lead) | ({f"pid:{lead.source_id}"} if lead.source == "signal" else set()):
                    known.keys.setdefault(k, why)
        return known

    @staticmethod
    def person_keys(person: dict) -> set[str]:
        from gtm.agentspec import person_keys
        keys = person_keys(name=person.get("name") or "", company=person.get("company") or "",
                           linkedin_url=person.get("profile_url") or "")
        if person.get("public_id"):
            keys.add("li:" + str(person["public_id"]).lower())
        if person.get("id"):
            keys.add("pid:" + str(person["id"]))
        return keys

    def why(self, person: dict) -> str:
        hit = sorted(self.person_keys(person) & set(self.keys))
        return self.keys[hit[0]] if hit else ""

    def add(self, lead: Lead, campaign: str) -> None:
        from gtm.agentspec import lead_keys
        for k in lead_keys(lead) | {f"pid:{lead.source_id}"}:
            self.keys.setdefault(k, f"already a lead in {campaign}")


# --------------------------------------------------------------------------- calls and their budget
class NoBudget(Exception):
    """The account's (or this group's) calls for today are used up."""


class Stop(Exception):
    """The account cannot be used any more in this run (rate limiter, push-back, signed out)."""


class Calls:
    """Every Unipile call the scout makes, counted against the account's daily budget in linkedin/state.json
    (shared by every agent on the account), with push-back handled like the LinkedIn channel does."""

    def __init__(self, client: Unipile, book, acc: dict, at: datetime):
        self.client, self.book, self.acc, self.at = client, book, acc, at
        self.used = {"search": 0, "profile": 0}
        self.quota: int | None = None          # this group's share of the searches
        self.stopped = ""
        self.errors: list[str] = []

    def left(self, kind: str = "search") -> int:
        n = self.book.left(self.acc, kind, self.at)
        return min(n, self.quota) if kind == "search" and self.quota is not None else n

    def __call__(self, kind: str, fn, *args, **kw):
        if self.stopped:
            raise Stop(self.stopped)
        if self.left(kind) <= 0:
            raise NoBudget(kind)
        self.book.record(self.acc, kind, self.at)
        self.used[kind] += 1
        if kind == "search" and self.quota is not None:
            self.quota -= 1
        try:
            return getattr(self.client, fn)(self.acc["account_id"], *args, **kw)
        except Throttled as exc:
            self.stopped = f"Unipile's rate limiter stopped LinkedIn account {self.acc['name']} for this run"
            log.info("%s: %s", self.stopped, exc)
        except InviteLimit as exc:          # 403 usage limit on a search: LinkedIn's search limit
            self.book.pause_searches(self.acc, str(exc), self.at)
            self.stopped = f"LinkedIn limited searches on account {self.acc['name']}"
        except PushBack as exc:
            self.book.pause(self.acc, str(exc), self.at)
            self.stopped = f"LinkedIn pushed back on account {self.acc['name']}"
        except Disconnected as exc:
            self.book.disconnect(self.acc, str(exc), self.at)
            self.stopped = f"LinkedIn account {self.acc['name']} is disconnected"
        except NotFound:
            return None
        except UnipileError as exc:
            log.warning("Signal search %s failed: %s", fn, exc)
            self.errors.append(f"{fn}: {str(exc)[:160]}")
            return None
        raise Stop(self.stopped)


# --------------------------------------------------------------------------- the scout for one agent
@dataclass
class Candidate:
    person: dict
    signal: dict

    @property
    def strength(self) -> int:
        return STRENGTH.get(self.signal.get("action", ""), 9)


@dataclass
class ScoutResult:
    ran: bool = False
    added: int = 0
    by_group: dict[str, dict] = field(default_factory=dict)   # group -> {found, added}
    calls: int = 0
    profiles: int = 0
    stopped: str = ""
    skipped_prefilter: int = 0
    newly_unavailable: dict[str, str] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)


def _rotate(items: list[str], start: int, n: int) -> list[str]:
    if not items:
        return []
    return [items[(start + i) % len(items)] for i in range(min(n, len(items)))]


def _key(person: dict) -> str:
    return (person.get("public_id") or person.get("id") or "").lower()


class Scout:
    """One agent's daily look at its signals. `qualify(leads)` scores leads in place (the Qualifier);
    `enrich(leads)` looks up and verifies emails in place (None for a LinkedIn-only agent)."""

    def __init__(self, *, campaign_dir: Path, spec: dict, client: Unipile, book, accounts: list[dict],
                 at: datetime, known: Known, room: int, qualify, enrich=None):
        from gtm.agentspec import person_icp
        self.cdir, self.name, self.spec = Path(campaign_dir), Path(campaign_dir).name, spec
        self.client, self.book, self.accounts, self.at = client, book, accounts, at
        self.known, self.room = known, max(0, min(int(room), MAX_ADDED_PER_RUN))
        self.qualify, self.enrich = qualify, enrich
        from gtm.agentspec import icp_hash
        self.icp = person_icp(spec)
        self.groups = groups_for(spec)
        self.st = load_state(self.cdir)
        if self.st.get("icp_hash") != icp_hash(spec):      # a new target: look at everyone again
            self.st["seen"], self.st["backlog"] = [], []
            self.st["icp_hash"] = icp_hash(spec)
        self.cands: dict[str, Candidate] = {}
        self.result = ScoutResult()
        self.calls: Calls | None = None
        self.today = at.astimezone(UTC).date().isoformat()

    # ----- the day's run -------------------------------------------------------
    def due(self) -> bool:
        return str(self.st.get("last_run") or "")[:10] != self.today

    def _account(self) -> dict | None:
        """The usable account with the most searches left today (in its working hours, not paused)."""
        from gtm.linkedin import in_hours
        best, most = None, 0
        for acc in self.accounts:
            e = self.book.entry(acc, self.at)
            if e.get("status") != "ok" or not in_hours(acc, self.at):
                continue
            n = self.book.left(acc, "search", self.at)
            if n > most:
                best, most = acc, n
        return best

    def run(self) -> ScoutResult:
        if not self.due() or self.room <= 0:
            return self.result
        acc = self._account()
        if acc is None:                    # outside working hours, paused, or today's searches used: later
            return self.result
        self.result.ran = True
        self.calls = Calls(self.client, self.book, acc, self.at)
        self._harvest()
        self._process()
        self._finish()
        return self.result

    def _harvest(self) -> None:
        order = [g for g in GROUPS if g in self.groups]
        shift = int(self.st["cursors"].get("group_shift") or 0)
        order = order[shift % len(order):] + order[:shift % len(order)] if order else []
        self.st["cursors"]["group_shift"] = shift + 1          # no group always goes last
        for i, g in enumerate(order):
            left = self.calls.book.left(self.calls.acc, "search", self.at)
            self.calls.quota = max(MIN_GROUP_CALLS, left // max(1, len(order) - i))
            try:
                getattr(self, f"_g_{g}")(self.groups[g])
            except NoBudget:
                continue
            except Stop:
                break
        self.calls.quota = None

    # ----- candidates ------------------------------------------------------------
    def _add(self, person: dict | None, signal: dict) -> None:
        if not person:
            return
        k = _key(person)
        if not k:
            return
        c = Candidate(person, {**signal, "at": now_iso(self.at)})
        old = self.cands.get(k)
        if old is None or c.strength < old.strength:
            self.cands[k] = c

    def _rot(self, group: str, items: list[str]) -> list[str]:
        rot = self.st["cursors"].setdefault("rotate", {})
        start = int(rot.get(group) or 0)
        picked = _rotate(items, start, ITEMS_PER_RUN[group])
        rot[group] = (start + len(picked)) % max(1, len(items))
        return picked

    # ----- posts: keywords, competitors, experts ---------------------------------------
    def _seen_post(self, pid: str) -> bool:
        return pid in set(self.st["cursors"].get("seen_posts") or [])

    def _queue_posts(self, group: str, posts: list[dict], item: str, by: str, exclude: str = "") -> None:
        pending = self.st["cursors"].setdefault("posts", [])
        have = {p.get("id") for p in pending}
        for post in posts[:POSTS_PER_ITEM]:
            pid = str(post.get("id") or "")
            if not pid or pid in have or self._seen_post(pid):
                continue
            author = person_from(post.get("author") or {})
            pending.append({"id": pid, "group": group, "item": item, "url": str(post.get("share_url") or ""),
                            "by": by or (author or {}).get("name", ""), "exclude": exclude,
                            "author": author if group == "keywords" else None,
                            "comments": "", "reactions": "", "pages": {"comments": 0, "reactions": 0},
                            "done": {"comments": False, "reactions": False}})
        self.st["cursors"]["posts"] = pending[-PENDING_KEEP:]

    def _work_posts(self, group: str) -> None:
        """Comments and reactions of the group's waiting posts, page by page (resumable)."""
        for ref in [p for p in self.st["cursors"].get("posts") or [] if p.get("group") == group]:
            topic = ref.get("item", "")
            base = {"group": group, "url": ref.get("url", ""), "topic": topic, "by": ref.get("by", "")}
            if ref.get("author"):
                self._add(ref["author"], {**base, "action": "posted",
                                          "text": f"Posted about {topic}"})
                ref["author"] = None
            for _ in range(PAGES_PER_POST):
                for kind in ("comments", "reactions"):
                    if ref["done"][kind] or ref["pages"][kind] >= PAGES_PER_POST:
                        continue
                    fn = "post_comments" if kind == "comments" else "post_reactions"
                    data = self.calls("search", fn, ref["id"], limit=PAGE_SIZE, cursor=ref[kind])
                    items, cursor = page(data or {})
                    ref["pages"][kind] += 1
                    ref[kind] = cursor
                    ref["done"][kind] = not cursor or data is None
                    action = "commented" if kind == "comments" else "reacted"
                    for row in items:
                        who = row.get("author") if kind == "comments" else row.get("sender")
                        if row.get("is_sender"):
                            continue
                        p = person_from(who or {})
                        if p and ref.get("exclude") and _norm(ref["exclude"]) in _norm(p.get("headline")):
                            continue                       # the competitor's own people
                        if p and ref.get("by") and p.get("name") == ref.get("by") and group == "experts":
                            continue                       # the expert answering on their own post
                        self._add(p, {**base, "action": action, "text": self._text(group, action, ref)})
            self._post_done(ref)

    def _post_done(self, ref: dict) -> None:
        if all(ref["done"][k] or ref["pages"][k] >= PAGES_PER_POST for k in ("comments", "reactions")):
            self.st["cursors"]["posts"] = [p for p in self.st["cursors"].get("posts") or [] if p is not ref]
            seen = [*(self.st["cursors"].get("seen_posts") or []), ref["id"]]
            self.st["cursors"]["seen_posts"] = seen[-SEEN_POSTS_KEEP:]

    @staticmethod
    def _text(group: str, action: str, ref: dict) -> str:
        verb = "Commented on" if action == "commented" else "Reacted to"
        if group == "keywords":
            return f"{verb} a post about {ref.get('item', '')}"
        who = ref.get("by") or ref.get("item", "")
        return f"{verb} a post by {who}" + (" (competitor)" if group == "competitors" else "")

    def _g_keywords(self, items: list[str]) -> None:
        self._work_posts("keywords")                       # yesterday's unfinished posts first
        for kw in self._rot("keywords", items):
            data = self.calls("search", "search_posts", kw, sort_by="DATE", date_posted="PAST_WEEK",
                              limit=POSTS_PER_ITEM)
            posts, _ = page(data or {})
            self._queue_posts("keywords", posts, kw, "")
            self._work_posts("keywords")

    def _resolved(self) -> dict:
        return self.st.setdefault("resolved", {})

    def _company(self, item: str) -> dict | None:
        """The competitor's company page {id, name}, found once and remembered."""
        res = self._resolved()
        if item in res:
            return res[item] or None
        m = re.search(r"linkedin\.com/company/([^/?#\s]+)", item, re.I)
        words = m.group(1).replace("-", " ") if m else item
        data = self.calls("search", "search_companies", words)
        rows, _ = page(data or {})
        if data is None:
            return None                                    # a failed call: try again another day
        slug = m.group(1).lower() if m else ""
        pick = next((r for r in rows if slug and str(r.get("public_identifier") or "").lower() == slug), None) or \
            next((r for r in rows if _norm(r.get("display_name")) == _norm(words)), None) or (rows[0] if rows else None)
        res[item] = {"id": str(pick.get("id")), "name": str(pick.get("display_name") or words)} \
            if pick and pick.get("id") else {}
        if not res[item]:
            self.st["cursors"].setdefault("not_found", {})[item] = "no LinkedIn company page matches"
        return res[item] or None

    def _g_competitors(self, items: list[str]) -> None:
        self._work_posts("competitors")
        for item in self._rot("competitors", items):
            comp = self._company(item)
            if not comp:
                continue
            data = self.calls("search", "user_posts", comp["id"], limit=POSTS_PER_ITEM)
            posts, _ = page(data or {})
            self._queue_posts("competitors", posts, item, comp["name"], exclude=comp["name"])
            self._work_posts("competitors")

    def _expert(self, item: str) -> dict | None:
        res = self._resolved()
        key = f"expert:{item}"
        if key in res:
            return res[key] or None
        pub = public_identifier(item)
        if pub:
            prof = self.calls("profile", "user_profile", pub, sections=())
            if prof is None:
                res[key] = {}
            else:
                p = person_from(prof) or {}
                res[key] = {"id": p.get("id") or pub, "name": p.get("name") or pub} if p else {}
        else:
            data = self.calls("search", "search_people", keywords=item)
            if data is None:
                return None
            rows, _ = page(data)
            p = person_from(rows[0]) if rows else None
            res[key] = {"id": p["id"] or p["public_id"], "name": p["name"] or item} if p else {}
        if not res[key]:
            self.st["cursors"].setdefault("not_found", {})[item] = "no LinkedIn profile matches"
        return res[key] or None

    def _g_experts(self, items: list[str]) -> None:
        self._work_posts("experts")
        for item in self._rot("experts", items):
            who = self._expert(item)
            if not who:
                continue
            data = self.calls("search", "user_posts", who["id"], limit=POSTS_PER_ITEM)
            posts, _ = page(data or {})
            self._queue_posts("experts", posts, item, who["name"])
            self._work_posts("experts")

    # ----- hiring ----------------------------------------------------------------
    def _location_ids(self) -> list[str]:
        """LinkedIn location ids for the ICP's first locations (search parameters), found once."""
        res = self._resolved().setdefault("locations", {})
        ids = []
        for loc in self.icp.get("locations", [])[:2]:
            if loc not in res:
                rows = self.calls("search", "search_parameters", "LOCATION", loc, limit=1)
                if rows is None:
                    continue
                res[loc] = str(rows[0].get("id")) if rows and rows[0].get("id") else ""
            if res[loc]:
                ids.append(res[loc])
        return ids

    def _people_title(self) -> str:
        """Whom to look for at a hiring company: the ICP's titles, else its seniority levels."""
        words = self.icp.get("job_titles", [])[:4] or self.icp.get("seniority", [])[:3]
        return " OR ".join(words)

    def _g_hiring_roles(self, items: list[str]) -> None:
        title = self._people_title()
        unavailable = self.st["unavailable"]
        if not title:
            why = "needs job titles in the target: they say whom to contact at the hiring companies"
            if unavailable.get("hiring_roles") != why:
                self.result.newly_unavailable["hiring_roles"] = why
            unavailable["hiring_roles"] = why
            return
        unavailable.pop("hiring_roles", None)
        done = self.st["cursors"].setdefault("hiring_seen", [])
        for role in self._rot("hiring_roles", items):
            loc = self._location_ids()
            data = self.calls("search", "search_jobs", role, location=loc or None, sort_by="DATE",
                              date_posted="PAST_WEEK", limit=JOBS_PER_SEARCH)
            jobs, _ = page(data or {})
            companies = []
            for job in jobs:
                comp = job.get("company") if isinstance(job.get("company"), dict) else {}
                cid = str(comp.get("id") or "")
                tag = f"{role.lower()}|{cid}"
                if not cid or tag in done or any(c[0].get("id") == cid for c in companies):
                    continue
                companies.append((comp, job))
                if len(companies) >= COMPANIES_PER_ROLE:
                    break
            for comp, job in companies:
                cid = str(comp.get("id"))
                ppl = self.calls("search", "search_people", title=title, current_company=[cid],
                                 location=loc or None)
                done.append(f"{role.lower()}|{cid}")
                rows, _ = page(ppl or {})
                cname = str(comp.get("name") or "")
                jt = str(job.get("title") or role)
                for row in rows:
                    p = person_from(row)
                    if p:
                        p["company"] = cname
                    self._add(p, {"group": "hiring_roles", "action": "hiring", "topic": role, "by": cname,
                                  "job_title": jt, "url": str(job.get("url") or ""),
                                  "text": f"{cname} is hiring: {jt}"})
        self.st["cursors"]["hiring_seen"] = done[-SEEN_POSTS_KEEP:]

    # ----- job changes -----------------------------------------------------------
    def _sales_navigator(self) -> bool | None:
        """Whether the account has Sales Navigator, from Unipile's account record (not a LinkedIn call)."""
        try:
            account = self.client.account(self.calls.acc["account_id"])
        except UnipileError as exc:
            log.warning("Could not read LinkedIn account %s: %s", self.calls.acc["name"], exc)
            return None
        return any("sales" in p for p in Unipile.products(account))

    def _g_job_changes(self, items: list[str]) -> None:
        unavailable = self.st["unavailable"]
        has = self._sales_navigator()
        if has is None:
            return
        if not has:
            if unavailable.get("job_changes") != JOB_CHANGES_UNAVAILABLE:
                self.result.newly_unavailable["job_changes"] = JOB_CHANGES_UNAVAILABLE
            unavailable["job_changes"] = JOB_CHANGES_UNAVAILABLE
            return
        titles = [x for x in items if x.strip()] or self.icp.get("job_titles", [])
        cur = self.st["cursors"].setdefault("job_changes", {})
        offset = int(cur.get("offset") or 0)
        data = self.calls("search", "sales_search_people", changed_jobs=True, titles=titles[:5] or None,
                          limit=JOBS_PER_SEARCH, offset=offset)
        if data is None:                  # Sales Navigator refused or does not know the search
            last = self.calls.errors[-1] if self.calls.errors else ""
            detail = last.split(": ", 1)[-1][:120] if last.startswith("sales_search_people") else "not found"
            reason = f"not available on this account: the Sales Navigator search did not answer ({detail})"
            if unavailable.get("job_changes") != reason:
                self.result.newly_unavailable["job_changes"] = reason
            unavailable["job_changes"] = reason
            return
        unavailable.pop("job_changes", None)
        rows, cursor = page(data)
        cur["offset"] = 0 if len(rows) < JOBS_PER_SEARCH else offset + len(rows)
        for row in rows:
            p = person_from(row)
            if p and not p.get("company"):
                p["title"], p["company"] = split_headline(p.get("headline") or "")
            self._add(p, {"group": "job_changes", "action": "changed_jobs", "topic": "",
                          "by": (p or {}).get("company", ""), "url": (p or {}).get("profile_url", ""),
                          "text": "Changed jobs recently" + (f": now at {p['company']}" if p and p.get("company") else "")})

    # ----- people -> leads ---------------------------------------------------------------
    def _log(self, rows: list, c: Candidate, status: str, reason: str = "", fit: int | None = None) -> None:
        p = c.person
        g = c.signal.get("group", "")
        tot = self.result.by_group.setdefault(g, {"found": 0, "added": 0})
        tot["found"] += 1
        tot["added"] += status == "added"
        title, company = p.get("title") or "", p.get("company") or ""
        if not title and not company:
            title, company = split_headline(p.get("headline") or "")
        rows.append({"at": now_iso(self.at), "group": g, "signal": c.signal.get("text", ""),
                     "url": c.signal.get("url", ""),
                     "person": {"name": p.get("name", ""), "title": title, "company": company,
                                "linkedin_url": p.get("profile_url") or
                                (f"https://www.linkedin.com/in/{p['public_id']}" if p.get("public_id") else "")},
                     "fit": fit if fit is not None else 0, "status": status, **({"reason": reason} if reason else {})})

    def _process(self) -> None:
        seen = list(self.st.get("seen") or [])
        seen_set = set(seen)
        backlog = [Candidate(b["person"], b["signal"]) for b in self.st.get("backlog") or []
                   if isinstance(b, dict) and isinstance(b.get("person"), dict)]
        for b in backlog:
            k = _key(b.person)
            if k and k not in self.cands:
                self.cands[k] = b
        exclude = [x for x in self.groups.get("competitors", []) if not public_identifier(x) and "/" not in x]
        rows: list[dict] = []
        todo: list[Candidate] = []
        for k, c in sorted(self.cands.items(), key=lambda kv: kv[1].strength):
            if k in seen_set:
                continue
            why = prefilter(c.person, self.icp, exclude if c.signal.get("group") == "competitors" else [])
            if why:
                self.result.skipped_prefilter += 1
                seen.append(k)
                seen_set.add(k)
                continue
            if known := self.known.why(c.person):
                self._log(rows, c, "skipped", known)
                seen.append(k)
                seen_set.add(k)
                continue
            todo.append(c)
        # A profile read for the best candidates (as many as could fill the room, at most twice over).
        reads = min(MAX_PROFILES_PER_RUN, max(self.room * 2, 1))
        leads: list[tuple[Lead, Candidate]] = []
        left_over: list[Candidate] = []
        for c in todo:
            if len(leads) >= reads:
                left_over.append(c)
                continue
            person = c.person
            if self.calls is not None and not self.calls.stopped:
                try:
                    prof = self.calls("profile", "user_profile", person.get("id") or person["public_id"])
                    self.result.profiles += 1
                    person = with_profile(person, prof or {})
                except (NoBudget, Stop):    # no read left: the list's own data (headline) has to do
                    pass
            k = _key(c.person)
            why = prefilter(person, self.icp, exclude if c.signal.get("group") == "competitors" else []) or \
                self.known.why(person)
            if why:
                self._log(rows, Candidate(person, c.signal), "skipped", why)
                seen.append(k)
                continue
            if c.signal.get("action") == "changed_jobs" and person.get("company"):
                c = Candidate(c.person, {**c.signal, "by": person["company"],
                                         "text": f"Changed jobs recently: now at {person['company']}"})
            lead = lead_from(person, c.signal)
            if not lead.first_name:
                self._log(rows, Candidate(person, c.signal), "skipped", "no name on the profile")
                seen.append(k)
                continue
            leads.append((lead, Candidate(person, c.signal)))
        if leads:
            self.qualify([lead for lead, _ in leads])
        fits: list[tuple[Lead, Candidate]] = []
        for lead, c in leads:
            k = _key(c.person)
            if lead.status == "rejected":
                self._log(rows, c, "skipped", lead.reject_reason, lead.fit_score)
                seen.append(k)
            elif lead.fit_score is None:
                left_over.append(c)                       # not scored this time: try again tomorrow
            elif len(fits) >= self.room:
                left_over.append(c)
            else:
                fits.append((lead, c))
        added = self._keep(fits, rows, seen)
        self.result.added = added
        append_found(self.cdir, rows)
        self.st["seen"] = seen[-SEEN_KEEP:]
        self.st["backlog"] = [{"person": c.person, "signal": c.signal} for c in left_over][:BACKLOG_KEEP]

    def _keep(self, fits: list[tuple[Lead, Candidate]], rows: list, seen: list) -> int:
        """Save the fits as leads: an email lookup first when the agent emails, else ready for LinkedIn."""
        if not fits:
            return 0
        leads = [lead for lead, _ in fits]
        if self.enrich is not None:
            self.enrich(leads)
        else:
            for lead in leads:
                lead.move("qualified")                 # scored; a LinkedIn-only agent needs no email
        store = LeadStore(self.cdir)
        all_leads = store.load()
        have = {x.key for x in all_leads}
        added = 0
        for lead, c in fits:
            seen.append(_key(c.person))
            if lead.key in have:
                continue
            if lead.status == "rejected":
                self._log(rows, c, "skipped", lead.reject_reason, lead.fit_score)
                continue
            all_leads.append(lead)
            have.add(lead.key)
            self.known.add(lead, self.name)
            added += 1
            self._log(rows, c, "added", "" if lead.email or self.enrich is None else "no email found",
                      lead.fit_score)
        store.save(all_leads)
        return added

    # ----- state, stats, activity ------------------------------------------------------
    def _finish(self) -> None:
        from gtm import agentspec
        st, r = self.st, self.result
        if self.calls is not None:
            r.calls, r.stopped, r.errors = self.calls.used["search"], self.calls.stopped, \
                [*r.errors, *self.calls.errors]
        st["last_run"] = now_iso(self.at)
        day = st.get("searches_today") if isinstance(st.get("searches_today"), dict) else {}
        count = int(day.get("count") or 0) if day.get("date") == self.today else 0
        st["searches_today"] = {"date": self.today, "count": count + r.calls}
        for g, v in r.by_group.items():
            t = st["totals"].setdefault(g, {"found": 0, "added": 0, "last_at": ""})
            t["found"] = int(t.get("found") or 0) + v["found"]
            t["added"] = int(t.get("added") or 0) + v["added"]
            t["last_at"] = now_iso(self.at)
        for g in self.groups:
            st["totals"].setdefault(g, {"found": 0, "added": 0, "last_at": ""})
        for g in list(st["unavailable"]):
            if g not in self.groups:
                st["unavailable"].pop(g)
        if r.stopped:
            st["last_stop"] = r.stopped
        save_state(self.cdir, st)
        for g, why in r.newly_unavailable.items():
            agentspec.activity(self.cdir, "signal_unavailable",
                               f"{LABELS.get(g, g).capitalize()} signals are not available", why)
        if r.added:
            parts = [f"{v['added']} {LABELS.get(g, g)}" for g, v in r.by_group.items() if v["added"]]
            agentspec.activity(self.cdir, "leads_found", f"{r.added} new lead{'s' if r.added != 1 else ''} found",
                               "From signals: " + ", ".join(parts), count=r.added)
        else:
            checked = sum(v["found"] for v in r.by_group.values())
            agentspec.activity(self.cdir, "signals_checked", "Checked LinkedIn signals",
                               f"No new fits today ({checked} people checked)" if checked else
                               "No new people engaged with your signals today")


# --------------------------------------------------------------------------- the autopilot step
def room(ap, name: str, emails: bool) -> int:
    """How many leads the agent still wants (its lead runway), 0 when it is full."""
    from gtm import agentspec
    from gtm.capacity import runway
    cfg = ap.cfg
    cdir = ap.store.dir / "campaigns" / name
    counts = LeadStore(cdir).counts()
    pool = sum(counts.get(k, 0) for k in ("verified", "qualified", "researched", "uploaded"))
    if pool >= cfg.leads_per_campaign:
        return 0
    want = agentspec.source_more(cdir)
    if emails:
        rw = ap._runway(name, counts)
        need = cfg.list_batch if rw is None else rw.need
    else:                                          # LinkedIn only: the agent's own (or the accounts') invitations
        per_day = agentspec.limits(cdir).get("invites_per_day")
        if per_day is None:
            from gtm.linkedin import DEFAULT_INVITES
            per_day = DEFAULT_INVITES
        rw = runway(per_day=float(per_day), qualified=counts.get("qualified", 0),
                    researched=counts.get("researched", 0), waiting=0, runway_days=cfg.runway_days,
                    max_runway_days=cfg.max_runway_days)
        need = rw.need
    if want:
        need = max(need, cfg.list_batch, agentspec.source_more_left(cdir))
    return max(0, min(need, cfg.leads_per_campaign - pool, MAX_ADDED_PER_RUN))


def run(ap) -> None:
    """The autopilot's Signal Scout step, before list building. Tests inject `ap.linkedin_client`."""
    from gtm import agentspec
    from gtm import linkedin as li
    s = ap.store
    names = []
    for name in ap.campaigns():
        cdir = s.dir / "campaigns" / name
        if not uses_signals(cdir) or not agentspec.sourcing_on(cdir):
            continue
        cs = ap._campaign(name)
        if cs.retired or cs.stop_reason or not s.is_approved("campaign_icp", name):
            continue
        if str(load_state(cdir).get("last_run") or "")[:10] != ap.wallclock().astimezone(UTC).date().isoformat():
            names.append(name)
    if not names:
        return
    accs = [a for a in li.accounts(s.dir, ap.cfg.booking.host_timezone) if a["enabled"]]
    if not accs:
        for name in names:
            ap.report.waiting.append(f"{name}: a LinkedIn account to watch its signals (connect one in Settings → "
                                     "Integrations)")
        return
    client = getattr(ap, "linkedin_client", None) or Unipile.from_env(s.client)
    if client is None:
        ap.report.waiting.append("the Layveo team to finish the LinkedIn set-up, to watch signals")
        return
    from gtm import activity
    activity.step("list_builder", "Watching LinkedIn signals")
    book, t = li.AccountBook(s.dir), ap.wallclock()
    known = Known.build(s.dir, _suppression(ap))
    try:
        for name in names:
            try:
                _one(ap, name, client, book, accs, t, known)
            except Exception as exc:  # noqa: BLE001 - one agent's scout must not stop the others
                from gtm.autopilot import OutOfBudget
                if isinstance(exc, OutOfBudget):
                    raise
                log.exception("Signal Scout for %s failed", name)
                ap.report.errors.append(f"{name}: signals: {type(exc).__name__}: {exc}"[:300])
    finally:
        book.save()


def _suppression(ap):
    from gtm.listbuilder import Suppression
    from gtm.schemas import BusinessBrain, GeneralICP
    s = ap.store
    try:
        excluded = s.load("general_icp", GeneralICP).excluded_domains
    except (FileNotFoundError, ValueError):
        excluded = []
    try:
        site = [s.load("brain", BusinessBrain).website]
    except (FileNotFoundError, ValueError):
        site = []
    return Suppression.load(ap.pipe.settings.data_dir / "suppression.txt", s.dir / "suppression.txt",
                            extra_domains=[*excluded, *site])


def _no_enricher(leads: list[Lead]) -> None:
    return None


def _one(ap, name: str, client, book, accs: list[dict], t: datetime, known: Known) -> None:
    from gtm import agentspec
    from gtm.schemas import CampaignICP
    s = ap.store
    cdir = s.dir / "campaigns" / name
    cs = ap._campaign(name)
    if not ap._may("list_builder", cs):
        return
    spec = agentspec.load(cdir) or {}
    chosen = agentspec.linkedin_accounts(cdir)
    pool = [a for a in accs if not chosen or a["account_id"] in chosen]
    if not pool:
        ap.report.waiting.append(f"{name}: one of its chosen LinkedIn accounts to be connected, to watch signals")
        return
    emails = sends_email(cdir, spec)
    n = room(ap, name, emails)
    if n <= 0:
        return
    providers = getattr(ap.pipe, "providers", None)
    if not emails:
        enrich = None                              # LinkedIn only: no email needed
    elif providers is None or not getattr(providers, "enrichers", None):
        enrich = _no_enricher                      # kept as found: the list step looks them up once a key is there
        ap.report.waiting.append(f"{name}: an Apollo or Treg key to find the emails of the people its signals find")
    else:
        def enrich(leads: list[Lead]) -> None:
            ap.pipe.enrich_new(name, leads)
    icp = s.load("campaign_icp", CampaignICP, campaign=name)
    brief = ap.pipe._brief(name)

    def qualify(leads: list[Lead]) -> None:
        """Scored by the Qualifier; out of AI credit, they stay unscored and are tried again tomorrow."""
        from gtm.llm import is_out_of_credit
        if getattr(ap, "no_ai", ""):
            ap._ai_wait(name, "scoring the people its signals found")
            return
        ap._check_budget()
        try:
            ap.pipe._prequalify(name, icp, brief, leads)
        except Exception as exc:
            if not is_out_of_credit(exc) or not hasattr(ap, "_out_of_credit"):
                raise
            ap._out_of_credit("signals")
            ap._ai_wait(name, "scoring the people its signals found")

    scout = Scout(campaign_dir=cdir, spec=spec, client=client, book=book, accounts=pool, at=t, known=known,
                  room=n, qualify=qualify, enrich=enrich)
    r = scout.run()
    if not r.ran:
        return
    if r.added:
        parts = ", ".join(f"{v['added']} {LABELS.get(g, g)}" for g, v in r.by_group.items() if v["added"])
        ap.report.actions.append(f"{name}: signals found {r.added} new lead{'s' if r.added != 1 else ''} ({parts})")
    if r.stopped:
        ap.report.waiting.append(f"{name}: {r.stopped}; the signal search goes on in the next run")
