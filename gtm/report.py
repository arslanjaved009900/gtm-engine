"""Results report: what the engine did for one client over the last N days, measured in meetings.

Built only from the client folder (replies.jsonl per campaign, meetings.json, crm/deals.json,
followups.json, knowledge/unanswered.md), so it needs no keys and no network. Written to
``reports/results-<date>.md`` and ``.json`` for the page and for sending to the client.
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from gtm.crm import STAGES

POSITIVE = {"interested", "question", "referral"}
NOT_A_PERSON = {"out_of_office", "bounce_or_auto"}


def _at(value: str) -> datetime | None:
    try:
        t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text().splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def results(client_dir: Path, *, days: int = 7, at: datetime | None = None) -> dict:
    client_dir = Path(client_dir)
    t = at or datetime.now(timezone.utc)
    since = t - timedelta(days=days)

    campaigns: dict[str, dict] = {}
    totals = Counter()
    for path in sorted((client_dir / "campaigns").glob("*/replies.jsonl")):
        name = path.parent.name
        c = Counter()
        for row in _rows(path):
            when = _at(row.get("at", ""))
            cat = row.get("category", "")
            if row.get("status") == "draft":
                c["drafts_waiting"] += 1
            if when is None or when < since or cat.startswith("follow_up") or cat == "reminder":
                continue
            if cat in NOT_A_PERSON:
                continue
            c["replies"] += 1
            c["positive"] += cat in POSITIVE
            c["unsubscribes"] += cat == "unsubscribe"
            c["answered_by_agent"] += row.get("status") == "answered"
        campaigns[name] = dict(c)
        totals.update(c)

    book = json.loads((client_dir / "meetings.json").read_text()) if (client_dir / "meetings.json").exists() else {}
    meetings = book.get("meetings", [])
    booked = [m for m in meetings if (_at(m.get("booked_at", "")) or since - timedelta(1)) >= since]
    for m in booked:
        campaigns.setdefault(m.get("campaign", ""), {})
        campaigns[m.get("campaign", "")]["meetings_booked"] = campaigns[m.get("campaign", "")].get(
            "meetings_booked", 0) + 1
    upcoming = sorted((m for m in meetings if m.get("status") in ("booked", "rescheduled")
                       and (_at(m["start"]) or t) > t), key=lambda m: m["start"])
    outcomes = Counter(m.get("status", "").replace("-", "_") for m in meetings
                       if m.get("status") in ("held", "no_show", "no-show", "cancelled")
                       and (_at(m.get("outcome_at", "")) or t) >= since)

    deals_path = client_dir / "crm" / "deals.json"
    deals = json.loads(deals_path.read_text()) if deals_path.exists() else {}
    by_stage = Counter(d["stage"] for d in deals.values())

    fu_path = client_dir / "followups.json"
    follow = json.loads(fu_path.read_text()) if fu_path.exists() else []
    follow = follow.get("items", []) if isinstance(follow, dict) else follow
    due_soon = [i for i in follow if i.get("status") == "open" and (_at(i.get("due", "")) or t) <= t + timedelta(days=7)]

    unanswered_path = client_dir / "knowledge" / "unanswered.md"
    open_questions = [line[6:].strip() for line in unanswered_path.read_text().splitlines()
                      if line.startswith("- [ ] ")] if unanswered_path.exists() else []

    replies = totals["replies"]
    linkedin = linkedin_counts(client_dir, since)
    return {
        "client": client_dir.name, "from": since.isoformat(timespec="minutes"),
        "to": t.isoformat(timespec="minutes"), "days": days,
        "meetings_booked": len(booked),
        "meetings_held": outcomes["held"], "no_shows": outcomes["no_show"], "cancelled": outcomes["cancelled"],
        "replies": replies, "positive_replies": totals["positive"],
        "reply_to_meeting": round(len(booked) / replies, 3) if replies else 0.0,
        "answered_by_agent": totals["answered_by_agent"], "unsubscribes": totals["unsubscribes"],
        "drafts_waiting": totals["drafts_waiting"],
        "campaigns": {k: v for k, v in campaigns.items() if k},
        "upcoming_meetings": [{"email": m["email"], "start": m["start"], "campaign": m.get("campaign", ""),
                               "link": m.get("link", "")} for m in upcoming],
        "pipeline": {s: by_stage[s] for s in STAGES if by_stage[s]},
        "follow_ups_next_7d": len(due_soon), "open_questions": open_questions,
        "linkedin": linkedin,
        "sequence": sequence_counts(client_dir, since, t),
        "signals": signal_counts(client_dir, since, t),
    }


def signal_counts(client_dir: Path, since: datetime, until: datetime | None = None) -> dict:
    """What the Signal Scout checked and added (gtm/signals.py)."""
    from gtm.signals import counts
    return counts(client_dir, since, until)


def sequence_counts(client_dir: Path, since: datetime, until: datetime | None = None) -> dict:
    """What the outreach trees did: visits, follows, likes, invites, messages, emails, people finished."""
    from gtm.sequence import counts
    return counts(client_dir, since, until)


def linkedin_counts(client_dir: Path, since: datetime) -> dict:
    """LinkedIn invitations sent, accepted, messages sent and replies, since `since` (all campaigns)."""
    out = Counter(invites=0, accepted=0, messages=0, replies=0)
    for path in sorted(Path(client_dir).glob("campaigns/*/linkedin_state.json")):
        try:
            leads = json.loads(path.read_text())
        except ValueError:
            continue
        for row in leads.values() if isinstance(leads, dict) else []:
            for key, field in (("invites", "invited_at"), ("accepted", "accepted_at"), ("messages", "messaged_at"),
                               ("messages", "followed_up_at")):
                when = _at(row.get(field, ""))
                if when and when >= since and not (key == "accepted" and row.get("first_degree")):
                    out[key] += 1
        for row in _rows(path.parent / "replies.jsonl"):
            when = _at(row.get("at", ""))
            if row.get("channel") == "linkedin" and when and when >= since \
                    and row.get("category") not in NOT_A_PERSON:
                out["replies"] += 1
                out["messages"] += row.get("status") == "answered"
    return dict(out)


def to_markdown(r: dict, tz: str = "UTC") -> str:
    zone = ZoneInfo(tz)

    def when(iso: str) -> str:
        d = _at(iso)
        return d.astimezone(zone).strftime("%a %d %b, %H:%M") if d else iso

    lines = [f"# Results for {r['client']}: last {r['days']} days", "",
             f"**{r['meetings_booked']} meetings booked** from {r['replies']} replies "
             f"({r['positive_replies']} positive). Held {r['meetings_held']}, no-shows {r['no_shows']}, "
             f"cancelled {r['cancelled']}.", "",
             f"The agent answered {r['answered_by_agent']} replies itself; {r['drafts_waiting']} drafts are "
             f"waiting for a person. {r['unsubscribes']} people unsubscribed.", ""]
    li = r.get("linkedin") or {}
    if any(li.values()):
        lines += [f"LinkedIn: {li.get('invites', 0)} invitations sent, {li.get('accepted', 0)} accepted, "
                  f"{li.get('messages', 0)} messages, {li.get('replies', 0)} replies.", ""]
    sq = r.get("sequence") or {}
    if any(sq.get(k) for k in ("visits", "follows", "likes")):
        lines += [f"Outreach steps: {sq.get('visits', 0)} profile visits, {sq.get('follows', 0)} follows, "
                  f"{sq.get('likes', 0)} post likes, {sq.get('emails', 0)} emails; {sq.get('finished', 0)} people "
                  f"finished their steps.", ""]
    from gtm.signals import summary
    if line := summary(r.get("signals") or {}):
        lines += [line, ""]
    if r["campaigns"]:
        lines += ["## By campaign", "", "| Campaign | Replies | Positive | Meetings | Drafts waiting |",
                  "|---|---|---|---|---|"]
        for name, c in sorted(r["campaigns"].items()):
            lines.append(f"| {name} | {c.get('replies', 0)} | {c.get('positive', 0)} | "
                         f"{c.get('meetings_booked', 0)} | {c.get('drafts_waiting', 0)} |")
        lines.append("")
    if r["upcoming_meetings"]:
        lines += ["## Coming up", ""]
        lines += [f"- {when(m['start'])} ({tz}): {m['email']}" + (f", {m['campaign']}" if m["campaign"] else "")
                  for m in r["upcoming_meetings"]]
        lines.append("")
    if r["pipeline"]:
        lines += ["## Pipeline", ""] + [f"- {s.replace('_', ' ')}: {n}" for s, n in r["pipeline"].items()] + [""]
    if r["open_questions"]:
        lines += ["## Questions leads asked that we could not answer", "",
                  "Add the answers to the knowledge centre and the agent will use them.", ""]
        lines += [f"- {q}" for q in r["open_questions"]] + [""]
    if r["follow_ups_next_7d"]:
        lines += [f"{r['follow_ups_next_7d']} follow-ups are due in the next 7 days.", ""]
    return "\n".join(lines).rstrip() + "\n"


def write(client_dir: Path, *, days: int = 7, tz: str = "UTC", at: datetime | None = None) -> Path:
    r = results(client_dir, days=days, at=at)
    out = Path(client_dir) / "reports"
    out.mkdir(parents=True, exist_ok=True)
    stem = f"results-{(at or datetime.now(timezone.utc)).date().isoformat()}"
    (out / f"{stem}.json").write_text(json.dumps(r, indent=2))
    path = out / f"{stem}.md"
    path.write_text(to_markdown(r, tz))
    return path
