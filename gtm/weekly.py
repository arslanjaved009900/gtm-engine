"""Nova's weekly report for the client: meetings first, then replies, spend and LinkedIn.

Once a week per client (on Monday, or when 7 days have passed since the last one) the autopilot writes
`reports/weekly-<YYYY-MM-DD>.md` and `reports/weekly-latest.json`, and Nova posts a short summary in the
team chat. The app shows the report and emails it to the client (it sets "emailed" once it has).

Built only from the client folder (meetings.json, replies.jsonl, the spend ledger in
autopilot/status.json, LinkedIn state when there is any): no keys, no model call, no network.
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from gtm.sequence import counts as seq_counts
from gtm.signals import counts as signal_counts
from gtm.meetings import _at, campaign_meetings

UTC = timezone.utc
POSITIVE = {"interested", "question", "referral"}
NOT_A_REPLY = {"out_of_office", "bounce_or_auto", "reminder"}
LATEST = "reports/weekly-latest.json"


def _rows(path: Path) -> list[dict]:
    out = []
    if path.exists():
        for line in path.read_text().splitlines():
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict):
                out.append(item)
    return out


def _load(path: Path, default):
    try:
        return json.loads(path.read_text()) if path.exists() else default
    except ValueError:
        return default


def due(client_dir: Path, at: datetime) -> bool:
    """Mondays (once), or 7 days after the last report when a Monday was missed."""
    last = _at(_load(Path(client_dir) / LATEST, {}).get("generated_at", ""))
    if last is None:
        return at.weekday() == 0
    if last.date() == at.date():
        return False
    return at.weekday() == 0 or at - last >= timedelta(days=7)


def build(client_dir: Path, at: datetime) -> dict:
    client_dir = Path(client_dir)
    since = at - timedelta(days=7)
    in_week = lambda v: (lambda t: t is not None and since <= t <= at)(_at(v or ""))  # noqa: E731

    # Meetings
    meetings = _load(client_dir / "meetings.json", {}).get("meetings", [])
    per_campaign_meetings = campaign_meetings(client_dir, since)
    booked = [m for m in meetings if in_week(m.get("booked_at"))]
    held = [m for m in meetings if m.get("status") == "held" and in_week(m.get("outcome_at"))]
    no_shows = [m for m in meetings if m.get("status") in ("no-show", "no_show") and in_week(m.get("outcome_at"))]
    upcoming = [m for m in meetings if m.get("status") in ("booked", "rescheduled")
                and (_at(m.get("start", "")) or since) > at]

    # Replies (people, not auto-replies, follow-ups or reminders)
    replies, positive, linkedin_replies, drafts = Counter(), Counter(), 0, 0
    titles = {}
    for path in sorted((client_dir / "campaigns").glob("*/replies.jsonl")):
        name = path.parent.name
        for row in _rows(path):
            if row.get("status") == "draft":
                drafts += 1
            cat = str(row.get("category", ""))
            if not in_week(row.get("at")) or cat in NOT_A_REPLY or cat.startswith(("follow_up", "meeting")):
                continue
            replies[name] += 1
            positive[name] += cat in POSITIVE
            linkedin_replies += row.get("channel") == "linkedin"
    for brief in (client_dir / "campaigns").glob("*/brief.yaml"):
        try:                                   # JSON (written by the strategist) is valid YAML too
            titles[brief.parent.name] = str((yaml.safe_load(brief.read_text()) or {}).get("name", ""))
        except Exception:  # noqa: BLE001 - the slug is a fine title
            pass

    # Spend: AI and lead data, per day and per campaign, from the autopilot's ledger
    spend = _load(client_dir / "autopilot" / "status.json", {}).get("spend", {})
    cost = round(sum(v for d, v in (spend.get("days") or {}).items()
                     if since.date() < datetime.fromisoformat(d).date() <= at.date()), 2)
    by_campaign_spend = spend.get("campaigns") or {}

    # LinkedIn (files written by the LinkedIn channel; zeros when it is not used)
    li = Counter()
    for path in (client_dir / "campaigns").glob("*/linkedin_state.json"):
        for entry in (_load(path, {}) or {}).values():
            if not isinstance(entry, dict):
                continue
            li["invites"] += in_week(entry.get("invited_at"))
            li["accepted"] += in_week(entry.get("accepted_at"))
            li["messages"] += in_week(entry.get("messaged_at")) + in_week(entry.get("followed_up_at"))

    names = sorted(set(replies) | {c for c in per_campaign_meetings if c} | set(titles))
    by_campaign = []
    for name in names:
        mc = per_campaign_meetings.get(name, Counter())
        total_spend = round(float(by_campaign_spend.get(name, 0.0)), 2)
        all_time = campaign_meetings(client_dir).get(name, Counter())
        by_campaign.append({"campaign": name, "title": titles.get(name, "") or name,
                            "meetings_booked": mc["booked"], "held": mc["held"], "no_shows": mc["no_show"],
                            "replies": replies[name], "positive": positive[name],
                            "spend_to_date_usd": total_spend,
                            "cost_per_meeting_to_date": round(total_spend / all_time["booked"], 2)
                            if all_time["booked"] else None})
    by_campaign.sort(key=lambda c: (-c["meetings_booked"], -c["positive"], c["campaign"]))

    n_booked = len(booked)
    highlights = []
    if by_campaign and by_campaign[0]["meetings_booked"]:
        top = by_campaign[0]
        highlights.append(f"{top['title']} booked the most meetings ({top['meetings_booked']}).")
    if upcoming:
        highlights.append(f"{len(upcoming)} meeting{'s' if len(upcoming) != 1 else ''} coming up.")
    if drafts:
        highlights.append(f"{drafts} answer{'s' if drafts != 1 else ''} waiting for your approval.")
    if li["accepted"]:
        highlights.append(f"{li['accepted']} people accepted a LinkedIn invite.")
    if not n_booked and not sum(replies.values()):
        highlights.append("A quiet week: no meetings or replies yet.")
    return {
        "period": {"from": since.date().isoformat(), "to": at.date().isoformat()},
        "generated_at": at.astimezone(UTC).isoformat(timespec="seconds"),
        "meetings_booked": n_booked, "held": len(held), "no_shows": len(no_shows),
        "replies": sum(replies.values()), "positive": sum(positive.values()),
        "cost_usd": cost, "cost_per_meeting": round(cost / n_booked, 2) if n_booked else None,
        "by_campaign": by_campaign,
        "linkedin": {"invites": li["invites"], "accepted": li["accepted"], "messages": li["messages"],
                     "replies": linkedin_replies},
        "sequence": seq_counts(client_dir, since, at),
        "signals": signal_counts(client_dir, since, at),
        "upcoming_meetings": len(upcoming), "drafts_waiting": drafts,
        "highlights": highlights, "emailed": False,
    }


def to_markdown(r: dict, client: str) -> str:
    p = r["period"]
    cpm = f"${r['cost_per_meeting']:.2f} per meeting" if r["cost_per_meeting"] is not None else "no meetings yet"
    lines = [f"# Weekly report for {client}: {p['from']} to {p['to']}", "",
             f"**{r['meetings_booked']} meetings booked** this week. Held {r['held']}, no-shows {r['no_shows']}.", "",
             f"{r['replies']} replies, {r['positive']} of them positive. Spent ${r['cost_usd']:.2f} on AI and "
             f"lead data ({cpm}).", ""]
    li = r["linkedin"]
    if any(li.values()):
        lines += [f"LinkedIn: {li['invites']} invites sent, {li['accepted']} accepted, {li['messages']} messages, "
                  f"{li['replies']} replies.", ""]
    sq = r.get("sequence") or {}
    if any(sq.get(k) for k in ("visits", "follows", "likes")):
        lines += [f"Outreach steps: {sq.get('visits', 0)} profile visits, {sq.get('follows', 0)} follows, "
                  f"{sq.get('likes', 0)} post likes.", ""]
    from gtm.signals import summary
    if line := summary(r.get("signals") or {}):
        lines += [line, ""]
    if r["by_campaign"]:
        lines += ["## By campaign", "", "| Campaign | Meetings | Held | Replies | Positive | Spend to date |",
                  "|---|---|---|---|---|---|"]
        for c in r["by_campaign"]:
            lines.append(f"| {c['title']} | {c['meetings_booked']} | {c['held']} | {c['replies']} | "
                         f"{c['positive']} | ${c['spend_to_date_usd']:.2f} |")
        lines.append("")
    if r["highlights"]:
        lines += ["## Highlights", ""] + [f"- {h}" for h in r["highlights"]] + [""]
    return "\n".join(lines).rstrip() + "\n"


def summary_line(r: dict) -> str:
    cpm = f", about ${r['cost_per_meeting']:.2f} per meeting" if r["cost_per_meeting"] is not None else ""
    li = r["linkedin"]
    text = (f"Weekly report is ready: {r['meetings_booked']} meetings booked ({r['held']} held, "
            f"{r['no_shows']} no-shows) from {r['replies']} replies ({r['positive']} positive). "
            f"Spend ${r['cost_usd']:.2f}{cpm}.")
    if any(li.values()):
        text += f" LinkedIn: {li['accepted']} accepted invites, {li['replies']} replies."
    return text + " The full report is under Reports."


def write(client_dir: Path, at: datetime) -> dict:
    r = build(client_dir, at)
    out = Path(client_dir) / "reports"
    out.mkdir(parents=True, exist_ok=True)
    (out / f"weekly-{at.date().isoformat()}.md").write_text(to_markdown(r, Path(client_dir).name))
    latest = out / "weekly-latest.json"
    try:
        old = json.loads(latest.read_text()) if latest.exists() else {}
    except ValueError:
        old = {}
    if isinstance(old, dict) and old.get("period") == r.get("period"):
        # The same week written again: keep what the app recorded about sending it to the client.
        for k in ("emailed", "emailed_to", "emailed_at", "emailed_by", "sent_by_hand"):
            if k in old:
                r[k] = old[k]
    latest.write_text(json.dumps(r, indent=2))
    return r


def run(ap) -> dict | None:
    """The autopilot's weekly step: write the report when it is due and tell the team as Nova."""
    t = ap.wallclock()
    if not due(ap.store.dir, t):
        return None
    r = write(ap.store.dir, t)
    from gtm.chat import post
    post(ap.store, "nova", summary_line(r), to="you")
    ap.report.actions.append(f"wrote the weekly report ({r['meetings_booked']} meetings booked this week)")
    ap._emit("report.weekly", meetings_booked=r["meetings_booked"], cost_usd=r["cost_usd"])
    return r
