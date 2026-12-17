"""Pipeline (CRM): one deal per lead who answered, its stage, and the next thing to do.

Stored per client in `crm/deals.json` (keyed by the lead's email) with a summary in
`crm/summary.json` for the page: deals per stage, meetings booked and held, next actions due.
Stages only move forward, except to `lost` and back from `meeting_booked` when a meeting
is cancelled. Every move is kept in the deal's history.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from gtm.leads import now

STAGES = ("contacted", "replied", "interested", "nurture", "meeting_booked", "meeting_held",
          "qualified", "won", "lost")
# Order for "only move forward". nurture sits beside replied: a later yes still moves it on.
RANK = {"contacted": 0, "replied": 1, "nurture": 1, "interested": 2, "meeting_booked": 3,
        "meeting_held": 4, "qualified": 5, "won": 6, "lost": 7}

# Reply Handler category -> the stage it puts the deal in.
REPLY_STAGE = {
    "interested": "interested", "question": "replied", "objection": "replied", "referral": "replied",
    "not_now": "nurture", "not_interested": "lost", "unsubscribe": "lost", "wrong_person": "lost",
}


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(ts: str) -> datetime:
    return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


class Pipeline:
    """The client's deals. Cheap to load; every change saves at once (runs can stop part way)."""

    def __init__(self, client_dir: Path, clock=lambda: datetime.now(timezone.utc)):
        self.dir = client_dir / "crm"
        self.path = self.dir / "deals.json"
        self.clock = clock
        self.deals: dict[str, dict] = json.loads(self.path.read_text()) if self.path.exists() else {}

    # ------------------------------------------------------------------ writes
    def _save(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.deals, indent=2, sort_keys=True))
        (self.dir / "summary.json").write_text(json.dumps(self.summary(), indent=2))

    def deal(self, email: str, *, campaign: str = "", name: str = "", company: str = "") -> dict:
        key = email.strip().lower()
        d = self.deals.setdefault(key, {"email": key, "stage": "contacted", "campaign": campaign, "name": name,
                                        "company": company, "created_at": now(), "history": [],
                                        "next_action": "", "next_action_at": "", "owner": "autopilot"})
        for field, value in (("campaign", campaign), ("name", name), ("company", company)):
            if value and not d.get(field):
                d[field] = value
        return d

    def move(self, email: str, stage: str, reason: str, *, force: bool = False, **fields) -> dict:
        """Move a deal to `stage` if that is forward (or `lost`, or `force`). Returns the deal."""
        if stage not in STAGES:
            raise ValueError(f"unknown stage {stage}")
        d = self.deal(email, **{k: fields.pop(k) for k in ("campaign", "name", "company") if k in fields})
        old = d["stage"]
        if force or stage == "lost" or RANK[stage] > RANK[old] or (stage == "nurture" and old == "replied"):
            if stage != old:
                d["stage"] = stage
                d["history"].append({"at": now(), "from": old, "to": stage, "reason": reason})
        d.update(fields)
        self._save()
        return d

    def set_next(self, email: str, action: str, at: datetime | None, owner: str = "autopilot") -> dict:
        d = self.deal(email)
        d.update(next_action=action, next_action_at=_iso(at) if at else "", owner=owner)
        self._save()
        return d

    def on_reply(self, email: str, category: str, summary: str, *, campaign: str = "",
                 needs_human: bool = False) -> dict | None:
        stage = REPLY_STAGE.get(category)
        if stage is None:
            return None
        d = self.move(email, stage, f"reply: {category}: {summary}"[:300], campaign=campaign)
        if needs_human:
            self.set_next(email, "a person answers the reply draft", self.clock(), owner="you")
        elif stage == "lost":
            self.set_next(email, "", None)
        return d

    # ------------------------------------------------------------------ reads
    def due(self) -> list[dict]:
        """Deals whose next action is due now or overdue."""
        t = self.clock()
        return [d for d in self.deals.values()
                if d.get("next_action_at") and _parse(d["next_action_at"]) <= t and d["stage"] != "lost"]

    def summary(self) -> dict:
        t = self.clock()
        week = t - timedelta(days=7)
        by_stage = {s: 0 for s in STAGES}
        booked_week = held_week = 0
        for d in self.deals.values():
            by_stage[d["stage"]] = by_stage.get(d["stage"], 0) + 1
            for h in d["history"]:
                at = datetime.fromisoformat(h["at"].replace("Z", "+00:00"))
                if at >= week and h["to"] == "meeting_booked":
                    booked_week += 1
                if at >= week and h["to"] == "meeting_held":
                    held_week += 1
        return {"updated_at": now(), "deals": len(self.deals), "by_stage": by_stage,
                "meetings_booked_7d": booked_week, "meetings_held_7d": held_week,
                "actions_due": len([d for d in self.deals.values() if d.get("next_action_at")
                                    and _parse(d["next_action_at"]) <= t and d["stage"] != "lost"])}
