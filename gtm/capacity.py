"""Capacity Planner and test checkpoints: rules in code, no model calls.

Capacity: the client's sending inboxes (their real daily limits in Instantly) decide how many new people
a day the campaigns can reach. Each campaign keeps `runway_days` of people ready ahead of what it sends
(qualified, researched, or uploaded and not yet contacted), and no more than `max_runway_days`, so lists
are built and researched just in time instead of all at once.

Test checkpoints: a campaign runs its champion against one challenger. The Performance Analyst is only
asked to judge once every live version has reached `sample` people, they have had time to get the whole
sequence, and `wait_business_days` more have passed for late replies.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone


@dataclass
class Runway:
    per_day: float        # new people this campaign reaches a sending day
    ready: int            # people ready ahead: qualified, researched, or in Instantly not yet contacted
    days: float           # how many sending days that covers
    target: int           # people to keep ready (runway_days of sending)
    need: int             # people to add now to get back to the target (0 when enough)

    def summary(self) -> str:
        return (f"{self.ready} people ready, about {self.days:.0f} sending day(s) at {self.per_day:.0f} new "
                f"people a day")


def daily_sends(accounts: list, senders: list[str] | None = None) -> int:
    """Emails a day the client's inboxes can send in all: the sum of their real Instantly limits."""
    wanted = {s.lower() for s in senders} if senders else None
    return sum(a.daily_limit or 0 for a in accounts
               if a.active and (wanted is None or a.email.lower() in wanted))


def new_people_per_day(sends_per_day: int, steps: int) -> float:
    """Each person gets `steps` emails, so steady sending reaches sends / steps new people a day."""
    return sends_per_day / max(1, steps)


def runway(*, per_day: float, qualified: int, researched: int, waiting: int, runway_days: int,
           max_runway_days: int) -> Runway:
    ready = qualified + researched + waiting
    target = round(per_day * runway_days)
    days = ready / per_day if per_day else float("inf")
    need = 0 if days >= runway_days else max(0, min(target, int(per_day * max_runway_days)) - ready)
    return Runway(per_day, ready, days, target, need)


# --------------------------------------------------------------------------- test checkpoints
def variant_stats(step_rows: list[dict], variants: int) -> list[dict]:
    """Per version (by position): people contacted (first email sent), all emails sent, replies."""
    out = [{"contacted": 0, "sent": 0, "replies": 0} for _ in range(variants)]
    steps = sorted({int(r.get("step") or 0) for r in step_rows}) or [0]
    first = steps[0]
    for r in step_rows:
        v = int(r.get("variant") or 0)
        if not 0 <= v < variants:
            continue
        out[v]["sent"] += int(r.get("sent") or 0)
        out[v]["replies"] += int(r.get("replies") or 0)
        if int(r.get("step") or 0) == first:
            out[v]["contacted"] += int(r.get("sent") or 0)
    return out


def add_business_days(start: datetime, days: int) -> datetime:
    d = start
    while days > 0:
        d += timedelta(days=1)
        if d.weekday() < 5:
            days -= 1
    return d


def checkpoint_due(reached_at: str, sequence_days: int, wait_business_days: int,
                   now: datetime | None = None) -> tuple[bool, datetime]:
    """Due once the people who made up the sample have had the whole sequence (its last email goes
    `sequence_days` after the first) and `wait_business_days` more for late replies."""
    start = datetime.fromisoformat(reached_at)
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    due = add_business_days(start + timedelta(days=sequence_days), wait_business_days)
    return (now or datetime.now(timezone.utc)) >= due, due


def next_variant_id(taken: list[str]) -> str:
    for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        if c not in taken:
            return c
    return f"V{len(taken) + 1}"
