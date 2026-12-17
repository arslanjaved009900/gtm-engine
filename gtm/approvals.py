"""Approved drafts, and the Reply Handler's autonomy ladder.

The app lets a person approve a draft answer: a row of `campaigns/<c>/replies.jsonl` goes from status
"draft" to "approved" with {approved_text, approved_unchanged, approved_by, approved_at}. Each autopilot
run sends approved rows through the client's sender, in the lead's thread (email: `send_reply`; other
channels: the sender registered for them, see `register_channel_sender`), and marks them "sent" (or
"send_failed" with `send_error`).

Every approval is counted in `autonomy.json`. Once a client has approved `threshold` (default 20) drafts
without changing a word, and edited fewer than 20% of what they approved, the Reply Handler is promoted
from drafts to sending on its own (when `reply_auto_promote` is on, the default), and the client is told.
Sensitive replies (pricing, legal, hostile, an existing customer, unsure) always stay drafts: the Reply
Handler marks them `needs_human`, which no mode overrides.

Other kinds of approval live in `campaigns/<c>/approvals.jsonl`, one row per item, keyed by `id`
("<kind>:<key>"). Kind "lead" (an agent with check_each_lead, see gtm/agentspec.py): every lead that fits is
added as {"id", "kind": "lead", "key", "status": "pending", "name", "title", "company", "domain", "email",
"linkedin_url", "location", "fit_score", "fit_reasons", "person_keys", "requested_at"}; the app sets "status" to
"approved" or "rejected" (with "decided_by", "decided_at" and, for a rejection, "reason"). No one is contacted
before their row is approved; a rejected lead is never contacted.
"""

from __future__ import annotations

import importlib
import json
import logging
from pathlib import Path
from typing import Callable

from gtm.leads import jsonl_lines, now

log = logging.getLogger(__name__)

AUTONOMY = "autonomy.json"
DEFAULT_THRESHOLD = 20
MIN_THRESHOLD = 10              # a file edit cannot promote the agent after a handful of drafts
MAX_EDITED_SHARE = 0.2

# channel -> fn(ap, campaign, row, text): sends `text` as the answer to `row` in its thread, raises on
# failure. The LinkedIn channel registers its sender here when gtm.linkedin is imported, e.g.
#     from gtm.approvals import register_channel_sender
#     register_channel_sender("linkedin", send_linkedin_answer)
# A row reaches the sender with its replies.jsonl fields (reply_id, lead_email, chat_id, account_id...).
CHANNEL_SENDERS: dict[str, Callable] = {}


class SendLater(Exception):
    """Raised by a channel sender when the answer cannot go out yet but will later (outside the account's
    hours, today's cap reached, the account resting): the row stays approved for a later run."""


def register_channel_sender(channel: str, fn: Callable) -> None:
    CHANNEL_SENDERS[channel] = fn


def channel_sender(channel: str) -> Callable | None:
    """The sender for a non-email channel; imports gtm.<channel> once so it can register itself."""
    if channel not in CHANNEL_SENDERS and channel.isidentifier():
        try:
            importlib.import_module(f"gtm.{channel}")
        except Exception as exc:  # noqa: BLE001 - no such channel (yet): its rows wait
            log.debug("No sender for channel %s: %s", channel, exc)
    return CHANNEL_SENDERS.get(channel)


APPROVALS = "approvals.jsonl"
KINDS = ("lead",)


# --------------------------------------------------------------------------- reading the files
def _rows(path: Path) -> list[dict | str]:
    """replies.jsonl as rows; a line that is not JSON is kept as it is."""
    out: list[dict | str] = []
    for line in jsonl_lines(path.read_text()):
        try:
            item = json.loads(line)
        except ValueError:
            out.append(line)
            continue
        out.append(item if isinstance(item, dict) else line)
    return out


def _write(path: Path, rows: list[dict | str]) -> None:
    path.write_text("".join((r if isinstance(r, str) else json.dumps(r)) + "\n" for r in rows))


def has_approved(client_dir: Path) -> bool:
    """True when a person approved a draft that is not sent yet: the run has work to do."""
    for path in (Path(client_dir) / "campaigns").glob("*/replies.jsonl"):
        if any(isinstance(r, dict) and r.get("status") == "approved" for r in _rows(path)):
            return True
    return False


def load_autonomy(client_dir: Path) -> dict:
    path = Path(client_dir) / AUTONOMY
    try:
        data = json.loads(path.read_text()) if path.exists() else {}
    except ValueError:
        data = {}
    rep = data.setdefault("replies", {})
    rep.setdefault("approved_unchanged", 0)
    rep.setdefault("approved_edited", 0)
    rep.setdefault("promoted_at", "")
    rep.setdefault("threshold", DEFAULT_THRESHOLD)
    return data


def save_autonomy(client_dir: Path, data: dict) -> None:
    (Path(client_dir) / AUTONOMY).write_text(json.dumps(data, indent=2))


# --------------------------------------------------------------------------- sending
def _send_one(ap, campaign: str, row: dict) -> str | None:
    """Send one approved row. Returns None when sent, the reason when it failed, "wait" when it cannot
    be sent yet (no sender for its channel): it stays approved for a later run."""
    text = (row.get("approved_text") or row.get("answer") or "").strip()
    if not text:
        return "the approved answer is empty"
    channel = row.get("channel") or "email"
    if channel != "email":
        fn = channel_sender(channel)
        if fn is None:
            # TODO(linkedin): sent once gtm.linkedin registers its sender (see CHANNEL_SENDERS above).
            return "wait"
        try:
            fn(ap, campaign, row, text)
        except SendLater as exc:
            log.info("Approved %s reply %s waits: %s", channel, row.get("reply_id"), exc)
            return "wait"
        return None
    sender = ap._sender()
    if sender is None or not hasattr(sender, "send_reply"):
        return "wait"
    reply_to = row.get("reply_to_id") or row.get("reply_id", "")
    eaccount = row.get("eaccount", "")
    if not eaccount or not reply_to:
        return "no sending inbox recorded for this reply; answer it from the inbox"
    sender.send_reply(reply_to_id=reply_to, eaccount=eaccount, subject=row.get("subject", ""), text=text)
    return None


def send_approved(ap) -> int:
    """Send every approved draft, count the approvals, and promote the Reply Handler when it has earned it."""
    sent = 0
    data = load_autonomy(ap.store.dir)
    counted = False
    for path in sorted((ap.store.dir / "campaigns").glob("*/replies.jsonl")):
        campaign = path.parent.name
        rows = _rows(path)
        changed = False
        for row in rows:
            if not isinstance(row, dict) or row.get("status") != "approved":
                continue
            try:
                problem = _send_one(ap, campaign, row)
            except Exception as exc:  # noqa: BLE001 - one failed send must not stop the others
                log.warning("Sending approved reply %s failed: %s", row.get("reply_id"), exc)
                problem = f"{type(exc).__name__}: {exc}"
            if problem == "wait":
                ap.report.waiting.append(f"a {row.get('channel') or 'email'} sender to send approved replies in "
                                         f"{campaign}")
                continue
            if problem is None:
                row.update(status="sent", sent_at=now())
                sent += 1
                ap.report.actions.append(f"{campaign}: sent a reply {row.get('approved_by') or 'a person'} approved")
            else:
                row.update(status="send_failed", send_error=str(problem)[:300], failed_at=now())
                ap.report.errors.append(f"{campaign}: an approved reply to {row.get('from', '')} was not sent "
                                        f"({problem})"[:300])
            key = "approved_unchanged" if row.get("approved_unchanged") else "approved_edited"
            data["replies"][key] += 1
            counted = changed = True
        if changed:
            _write(path, rows)
    if counted:
        save_autonomy(ap.store.dir, data)
    maybe_promote(ap, data)
    return sent


# --------------------------------------------------------------------------- the ladder
def ready_for_promotion(rep: dict) -> bool:
    unchanged, edited = int(rep.get("approved_unchanged", 0)), int(rep.get("approved_edited", 0))
    threshold = max(int(rep.get("threshold") or DEFAULT_THRESHOLD), MIN_THRESHOLD)
    total = unchanged + edited
    return unchanged >= threshold and total > 0 and edited / total < MAX_EDITED_SHARE


def maybe_promote(ap, data: dict | None = None) -> bool:
    """Draft mode -> send mode, once, when the client trusts the drafts. Written to autopilot.json so the
    Agent settings page shows it (and a person can switch it back)."""
    data = data or load_autonomy(ap.store.dir)
    rep = data["replies"]
    if rep.get("promoted_at") or not getattr(ap.cfg, "reply_auto_promote", True):
        return False
    if ap.cfg.reply_mode != "draft" or not ready_for_promotion(rep):
        return False
    path = ap.store.dir / "autopilot.json"
    try:
        settings = json.loads(path.read_text() or "{}") if path.exists() else {}
    except ValueError:
        return False                               # an unreadable settings file is not ours to rewrite
    agents = dict(settings.get("agents") or {})
    agents["reply_handler"] = "auto"
    settings.update(agents=agents, reply_mode="send")
    path.write_text(json.dumps(settings, indent=2))
    ap.cfg = ap.cfg.model_copy(update={"reply_mode": "send", "agents": {**(ap.cfg.agents or {}),
                                                                         "reply_handler": "auto"}})
    rep["promoted_at"] = now()
    save_autonomy(ap.store.dir, data)
    text = (f"Good news: you approved {rep['approved_unchanged']} of the Reply Handler's drafts without changing "
            "them, so from now on it sends routine answers itself. Replies about pricing, legal matters, angry "
            "replies, existing customers and anything it is unsure about still wait for you. You can switch it "
            "back to drafts on the Agent settings page.")
    ap.report.actions.append("the Reply Handler now sends routine answers itself (promoted from drafts)")
    from gtm.chat import post
    post(ap.store, "nova", text, to="you", dedupe=True)
    ap._emit("replies.promoted", approved_unchanged=rep["approved_unchanged"],
             approved_edited=rep["approved_edited"])
    return True


# --------------------------------------------------------------------------- other kinds: leads
def approval_rows(campaign_dir: Path) -> list[dict | str]:
    path = Path(campaign_dir) / APPROVALS
    return _rows(path) if path.exists() else []


def lead_approvals(campaign_dir: Path) -> dict[str, dict]:
    """Lead key -> its approval row (kind "lead")."""
    return {str(r.get("key")): r for r in approval_rows(campaign_dir)
            if isinstance(r, dict) and r.get("kind") == "lead" and r.get("key")}


def _lead_row(lead, keys) -> dict:
    return {"id": f"lead:{lead.key}", "kind": "lead", "key": lead.key,
            "name": f"{lead.first_name} {lead.last_name}".strip(), "title": lead.title,
            "company": lead.company_name, "domain": lead.company_domain, "email": lead.email,
            "linkedin_url": lead.linkedin_url, "location": lead.location, "fit_score": lead.fit_score,
            "fit_reasons": list(lead.fit_reasons)[:5], "person_keys": sorted(keys)}


def request_lead_approvals(campaign_dir: Path, leads: list, keys: dict[str, list[str]] | None = None) -> int:
    """Add a pending row for each lead not asked about yet. Returns how many were added."""
    have = lead_approvals(campaign_dir)
    new = [{**_lead_row(lead, (keys or {}).get(lead.key, [])), "status": "pending", "requested_at": now()}
           for lead in leads if lead.key not in have]
    if new:
        path = Path(campaign_dir) / APPROVALS
        with path.open("a") as f:
            for row in new:
                f.write(json.dumps(row) + "\n")
    return len(new)


def record_lead_decision(campaign_dir: Path, lead, keys, status: str, by: str, reason: str = "") -> None:
    """Record a decision the person already made elsewhere (e.g. kept in the wizard's preview)."""
    rows = approval_rows(campaign_dir)
    rows = [r for r in rows if not (isinstance(r, dict) and r.get("kind") == "lead" and r.get("key") == lead.key)]
    rows.append({**_lead_row(lead, keys), "status": status, "decided_by": by, "decided_at": now(),
                 **({"reason": reason} if reason else {})})
    Path(campaign_dir).mkdir(parents=True, exist_ok=True)
    _write(Path(campaign_dir) / APPROVALS, rows)
