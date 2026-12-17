"""Inbox placement tests for our own sender: does each mailbox land in the inbox or in spam?

Seed inboxes are test accounts at the big providers (Gmail, Outlook, ...) that the agency controls, saved
as SEED_MAILBOXES (a JSON list, the same shape as MAILBOXES, kept with the other keys, never in the repo).

A test has two halves, a few minutes apart:
  1. send   one short, neutral email from each healthy mailbox to every seed, with a unique token in the
            subject (kept in native/placement_pending.json).
  2. check  each seed is searched over IMAP for the token, in the inbox and in the spam folder (Gmail
            "[Gmail]/Spam", Outlook "Junk Email", others "Junk" or "Spam"). The result per mailbox goes
            to native/placement.json: {mailbox: {tested_at, result: "inbox"|"spam"|"missing", seed}}.
            A mailbox found in spam at any seed rests (no sending) for 72 hours.

`gtm placement-test <client>` runs a half each time it is called (or both with --wait). The autopilot runs
a test every week, and before a campaign's first launch, when the client uses our own sender; with no seed
inboxes it warns and sending goes ahead.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timedelta, timezone

from gtm.providers.native import REST_HOURS, Mailbox, SeedImap, mailboxes_from_json

log = logging.getLogger(__name__)
UTC = timezone.utc

RESULTS, PENDING = "placement.json", "placement_pending.json"
CHECK_AFTER_MINUTES = 10        # give the seeds time to receive the tests
GIVE_UP_HOURS = 24              # a test still missing after a day counts as missing
EVERY_DAYS = 7


def load_seeds(client: str) -> list[Mailbox]:
    from gtm.providers.factory import optional_secret
    raw = optional_secret("SEED_MAILBOXES", client)
    if not raw:
        return []
    try:
        return mailboxes_from_json(raw)
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"SEED_MAILBOXES is not a valid list of mailboxes: {type(exc).__name__}") from exc


def _read(sender, name: str) -> dict:
    path = sender.dir / name
    try:
        return json.loads(path.read_text()) if path.exists() else {}
    except ValueError:
        return {}


def _write(sender, name: str, data: dict) -> None:
    (sender.dir / name).write_text(json.dumps(data, indent=2))


def results(sender) -> dict:
    return _read(sender, RESULTS)


def pending(sender) -> dict:
    return _read(sender, PENDING)


def last_tested(sender) -> datetime | None:
    times = [v.get("tested_at", "") for v in results(sender).values() if isinstance(v, dict)]
    times += [pending(sender).get("sent_at", "")]
    parsed = [datetime.fromisoformat(t) for t in times if t]
    return max(parsed) if parsed else None


def send_tests(sender, seeds: list[Mailbox]) -> dict:
    """Send one neutral test email from each healthy mailbox to every seed."""
    state = sender._boxstate()
    tests = {}
    for box in sender.boxes.values():
        if not box.active or state.get(box.email, {}).get("status", "active") == "suspended":
            continue
        token = f"ref {uuid.uuid4().hex[:8]}"
        subject = f"Quick check ({token})"
        body = f"Hi,\n\nJust making sure this address reaches you. No need to reply.\n\nThanks,\n{box.first_name}".strip()
        reached = []
        for seed in seeds:
            try:
                sender.smtp.send(box, sender._message(box, seed.email, subject, body))
                reached.append(seed.email)
            except Exception as exc:  # noqa: BLE001 - one failed send must not stop the test
                log.warning("Placement test from %s to %s failed: %s", box.email, seed.email, exc)
        if reached:
            tests[box.email] = {"token": token, "seeds": reached}
    data = {"sent_at": sender.clock().isoformat(), "tests": tests}
    _write(sender, PENDING, data)
    return data


def check_tests(sender, seeds: list[Mailbox], imap=None) -> dict:
    """Look for each test in the seeds' inbox and spam folders; record results and rest spam-landing
    mailboxes. Tests not found yet wait, up to a day, then count as missing."""
    imap = imap or getattr(sender, "seed_imap", None) or SeedImap()
    data = pending(sender)
    if not data.get("tests"):
        return {}
    by_email = {s.email: s for s in seeds}
    t = sender.clock()
    give_up = datetime.fromisoformat(data["sent_at"]) + timedelta(hours=GIVE_UP_HOURS) <= t
    out = results(sender)
    done = {}
    for mailbox, test in list(data["tests"].items()):
        seen: dict[str, str | None] = {}
        for seed_email in test["seeds"]:
            seed = by_email.get(seed_email)
            if seed is None:
                continue
            try:
                seen[seed_email] = imap.locate(seed, test["token"])
            except Exception as exc:  # noqa: BLE001 - a seed that cannot be read says nothing
                log.warning("Could not read seed %s: %s", seed_email, exc)
                seen[seed_email] = None
        spam = [e for e, where in seen.items() if where == "spam"]
        inbox = [e for e, where in seen.items() if where == "inbox"]
        if not spam and len(inbox) < len(test["seeds"]) and not give_up:
            continue                               # still on its way: look again next time
        result, seed = ("spam", spam[0]) if spam else ("inbox", inbox[0]) if inbox else ("missing", "")
        out[mailbox] = {"tested_at": t.isoformat(), "result": result, "seed": seed}
        done[mailbox] = result
        data["tests"].pop(mailbox)
        if result == "spam":
            sender.rest(mailbox, f"a placement test landed in spam at {seed}", hours=REST_HOURS)
    _write(sender, RESULTS, out)
    if data["tests"]:
        _write(sender, PENDING, data)
    else:
        (sender.dir / PENDING).unlink(missing_ok=True)
    return done


def step(sender, seeds: list[Mailbox], *, imap=None, force_send: bool = False) -> tuple[str, dict]:
    """Do the next half of a test: check pending tests once they had time to arrive, else send new ones
    when it is time (weekly, or `force_send`). Returns (what was done, details)."""
    data = pending(sender)
    t = sender.clock()
    if data.get("tests"):
        if datetime.fromisoformat(data["sent_at"]) + timedelta(minutes=CHECK_AFTER_MINUTES) > t:
            return "waiting", {}
        return "checked", check_tests(sender, seeds, imap)
    last = last_tested(sender)
    if force_send or last is None or last + timedelta(days=EVERY_DAYS) <= t:
        return "sent", send_tests(sender, seeds)
    return "nothing", {}


# --------------------------------------------------------------------------- in the autopilot run
def care(ap) -> None:
    """Our own sender only: warmup scores of Layveo Mailboxes (gtm/inboxkit.py), unhealthy mailboxes, and the
    weekly placement test."""
    sender = ap._sender()
    if sender is None or not hasattr(sender, "mailbox_health"):
        return
    from gtm import inboxkit
    synced = inboxkit.sync(sender, ap.store.client)      # Layveo Mailboxes: warmup scores; never raises
    if synced.get("scores"):
        log.info("Warmup scores updated for %s mailboxes", synced["scores"])
    health = sender.mailbox_health()
    if health["warnings"]:
        from gtm.chat import post
        for w in health["warnings"]:
            ap.report.waiting.append(f"a person: {w}")
        post(ap.store, "guardian", "Sending mailboxes need attention: " + "; ".join(health["warnings"]) + ".",
             to="you", dedupe=True)
    seeds = load_seeds(ap.store.client)
    if not seeds:
        return
    did, details = step(sender, seeds)
    if did == "sent":
        ap.report.actions.append(f"sent inbox placement tests from {len(details.get('tests', {}))} mailboxes")
    elif did == "checked" and details:
        spam = [m for m, r in details.items() if r == "spam"]
        ap.report.actions.append(f"inbox placement: {len(details) - len(spam)} of {len(details)} mailboxes "
                                 f"reach the inbox" + (f"; resting {', '.join(spam)}" if spam else ""))


def before_launch(ap) -> None:
    """Before a campaign's first launch with our own sender: start a placement test when none is recent.
    It warns and never blocks: sending goes ahead, and a mailbox found in spam rests when the result is in."""
    sender = ap._sender()
    if sender is None or not hasattr(sender, "mailbox_health"):
        return
    try:
        seeds = load_seeds(ap.store.client)
    except ValueError as exc:
        ap.report.waiting.append(f"a person to fix SEED_MAILBOXES ({exc})")
        return
    if not seeds:
        ap.report.waiting.append("seed inboxes (SEED_MAILBOXES) to test inbox placement; sending goes ahead "
                                 "without the test")
        return
    last = last_tested(sender)
    if pending(sender).get("tests") or (last and last + timedelta(days=EVERY_DAYS) > sender.clock()):
        return
    send_tests(sender, seeds)
    ap.report.actions.append("sent inbox placement tests before the first launch (results next run)")
