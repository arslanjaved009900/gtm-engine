"""Deliverability Guardian: hard caps enforced in code. It can only slow down or stop sending.

Two checks:
  * preflight(): before launch - sender inboxes healthy, list quality acceptable, limits capped.
  * monitor():   after launch - bounce and complaint rates against the caps.
Every decision is written to guardian.json; the Campaign Operator never sends above
the lowest daily limit the Guardian has set, and only a person can raise it again.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal

from gtm.config import Caps
from gtm.leads import Lead, now
from gtm.providers.base import CampaignStats, SenderAccount

Action = Literal["ok", "throttle", "pause", "block"]
SEVERITY = {"ok": 0, "throttle": 1, "pause": 2, "block": 3}


@dataclass
class Decision:
    action: Action
    daily_limit: int
    reasons: list[str] = field(default_factory=list)
    senders: list[str] = field(default_factory=list)
    at: str = field(default_factory=now)

    def escalate(self, action: Action, reason: str) -> None:
        self.reasons.append(reason)
        if SEVERITY[action] > SEVERITY[self.action]:
            self.action = action


class GuardianState:
    """Persisted ceiling for one campaign. Lowered by the Guardian, raised only by a person."""

    def __init__(self, campaign_dir: Path):
        self.path = campaign_dir / "guardian.json"

    def load(self) -> dict:
        return json.loads(self.path.read_text()) if self.path.exists() else {}

    def ceiling(self, default: int) -> int:
        return min(default, self.load().get("daily_limit_ceiling", default))

    def record(self, decision: Decision) -> None:
        state = self.load()
        state["daily_limit_ceiling"] = min(state.get("daily_limit_ceiling", decision.daily_limit),
                                           decision.daily_limit)
        state.setdefault("history", []).append(asdict(decision))
        state["history"] = state["history"][-200:]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(state, indent=2))

    def reset(self, limit: int, by: str) -> None:
        state = self.load()
        state["daily_limit_ceiling"] = limit
        state.setdefault("history", []).append({"action": "reset", "daily_limit": limit, "by": by, "at": now()})
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(state, indent=2))


def preflight(*, caps: Caps, requested_limit: int, ceiling: int, sender_emails: list[str],
              accounts: list[SenderAccount], leads: list[Lead]) -> Decision:
    limit = max(0, min(requested_limit, caps.max_daily_per_inbox, ceiling))
    d = Decision("ok", limit)
    if requested_limit > limit:
        d.reasons.append(f"daily limit capped at {limit} per inbox (requested {requested_limit})")

    if not sender_emails:
        d.escalate("block", "brief lists no sender_emails")
    by_email = {a.email: a for a in accounts}
    for email in (e.lower() for e in sender_emails):
        acct = by_email.get(email)
        if acct is None:
            d.reasons.append(f"{email}: not found in the Instantly workspace")
        elif not acct.active:
            d.reasons.append(f"{email}: inbox is not active")
        elif acct.warmup_score is not None and acct.warmup_score < caps.min_warmup_score:
            d.reasons.append(f"{email}: warmup score {acct.warmup_score} < {caps.min_warmup_score}")
        else:
            if acct.warmup_score is None:              # unknown yet: the sender ramps it up slowly
                d.reasons.append(f"{email}: no warmup score yet, sending starts small and ramps up")
            d.senders.append(email)
    if sender_emails and not d.senders:
        d.escalate("block", "no healthy sender inbox")

    ready = [lead for lead in leads if lead.status in ("researched", "uploaded")]
    if not ready:
        d.escalate("block", "no researched leads to send to")
    bad = [lead.key for lead in ready if lead.verification not in ("verified", "catch_all")]
    if bad:
        d.escalate("block", f"{len(bad)} leads without a verified email")
    if ready:
        share = sum(lead.verification == "catch_all" for lead in ready) / len(ready)
        if share > caps.max_catch_all_share:
            d.escalate("block", f"catch-all share {share:.0%} > {caps.max_catch_all_share:.0%}")
    if limit == 0:
        d.escalate("block", "daily limit is 0 (a previous pause set the ceiling; a person must reset it)")
    return d


def monitor(*, caps: Caps, stats: CampaignStats, current_limit: int, base_limit: int) -> Decision:
    d = Decision("ok", current_limit)
    if stats.sent < caps.min_sends_for_rates:
        d.reasons.append(f"only {stats.sent} sent; rates not judged below {caps.min_sends_for_rates}")
        return d
    bounce = stats.bounced / stats.sent
    complaint = stats.complaints / stats.sent
    if bounce >= caps.bounce_pause:
        d.escalate("pause", f"bounce rate {bounce:.1%} >= {caps.bounce_pause:.0%}")
    elif bounce >= caps.bounce_throttle:
        d.escalate("throttle", f"bounce rate {bounce:.1%} >= {caps.bounce_throttle:.0%}")
    if complaint >= caps.complaint_pause:
        d.escalate("pause", f"complaint rate {complaint:.2%} >= {caps.complaint_pause:.1%}")
    elif complaint >= caps.complaint_throttle:
        d.escalate("throttle", f"complaint rate {complaint:.2%} >= {caps.complaint_throttle:.1%}")
    if d.action == "throttle":
        d.daily_limit = min(current_limit, base_limit // 2)   # one step down, not a slide to zero
    elif d.action == "pause":
        d.daily_limit = 0
    if not d.reasons:
        d.reasons.append(f"bounce {bounce:.1%}, complaints {complaint:.2%}: within caps")
    return d
