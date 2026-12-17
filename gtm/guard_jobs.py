"""Hourly bounce check (Deliverability Guardian) for every live campaign, run by GitHub Actions.

For each client listed in GTM_GUARD_CLIENTS (comma-separated, set as the repository variable of
the same name), this pulls the client's folder from the GTM Engine page through the worker
gateway, runs the Guardian on every launched campaign that is not paused, and pushes back what
changed (guardian.json, launch.json, events.jsonl). The Guardian halves the daily limit at a 2%
bounce or 0.1% complaint rate and pauses the campaign at 3% or 0.3% (see gtm/guardian.py).

One client's failure never stops the others; the run exits non-zero afterwards so GitHub marks
it failed and emails the repository owner.

    python -m gtm.guard_jobs
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import sys
import tempfile
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from gtm.config import Settings, secret
from gtm.jobs import CLIENT_RE, changed_files, write_files
from gtm.store import ClientStore

log = logging.getLogger(__name__)


@dataclass
class GuardReport:
    checked: list[str] = field(default_factory=list)      # "client/campaign: ACTION (limit N) reasons"
    paused: list[str] = field(default_factory=list)       # "client/campaign" paused this run
    throttled: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def clients_to_watch(value: str | None) -> list[str]:
    names = [c.strip().lower() for c in (value or "").split(",") if c.strip()]
    return list(dict.fromkeys(names))                     # keep order, drop repeats


def live_campaigns(store: ClientStore) -> list[str]:
    """Campaigns launched in Instantly and not already paused by the Guardian."""
    root = store.dir / "campaigns"
    if not root.exists():
        return []
    out = []
    for d in sorted(root.iterdir()):
        launch = d / "launch.json"
        if not d.is_dir() or not launch.exists():
            continue
        rec = json.loads(launch.read_text())
        if rec.get("campaign_id") and rec.get("status") != "paused":
            out.append(d.name)
    return out


def _default_sender(client: str, settings: Settings | None = None):
    from gtm.providers.factory import native_sender, sender_mode
    if sender_mode(client) == "native":
        # The native sender's state is in the client folder: the one this run pulled, not the default.
        sender = native_sender(client, settings or Settings())
        if sender is None:
            raise ValueError(f"Set MAILBOXES_{client.upper().replace('-', '_')} for the native sender.")
        return sender
    from gtm.providers.instantly import Instantly
    return Instantly(secret("INSTANTLY_API_KEY", client))   # one Instantly workspace per client


def guard_client(client: str, call: Callable[..., dict], report: GuardReport,
                 make_sender: Callable[[str], object] = _default_sender) -> None:
    from gtm.events import JsonlEventLog
    from gtm.pipeline import Pipeline, Providers

    if not CLIENT_RE.match(client):
        report.errors.append(f"{client}: not a valid client name")
        return
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        before = write_files(root, client, call("pull", client=client).get("files") or [])
        store = ClientStore(root, client)
        campaigns = live_campaigns(store)
        if not campaigns:
            log.info("%s: no live campaigns.", client)
            return
        settings = dataclasses.replace(Settings(), data_dir=root)
        sender = _default_sender(client, settings) if make_sender is _default_sender else make_sender(client)
        pipe = Pipeline(store, None, settings,
                        providers=Providers(source=None, enrichers=[], verifier=None, sender=sender),
                        events=JsonlEventLog(root))
        for campaign in campaigns:
            name = f"{client}/{campaign}"
            try:
                d = pipe.guard(campaign)
            except Exception as exc:  # noqa: BLE001 - one campaign's failure must not stop the rest
                report.errors.append(f"{name}: {type(exc).__name__}: {exc}")
                log.error("Guard failed for %s:\n%s", name, traceback.format_exc())
                continue
            report.checked.append(f"{name}: {d.action.upper()} (limit {d.daily_limit}/inbox) "
                                  + "; ".join(d.reasons))
            if d.action == "pause":
                report.paused.append(name)
            elif d.action == "throttle":
                report.throttled.append(name)
        files = changed_files(root, client, before)
        if files:
            call("push", client=client, files=files)


def run(clients: list[str], call: Callable[..., dict],
        make_sender: Callable[[str], object] = _default_sender) -> GuardReport:
    report = GuardReport()
    for client in clients:
        try:
            guard_client(client, call, report, make_sender)
        except BaseException as exc:  # noqa: BLE001 - includes SystemExit from a gateway refusal
            if isinstance(exc, KeyboardInterrupt):
                raise
            report.errors.append(f"{client}: {type(exc).__name__}: {exc}")
            log.error("Guard failed for %s:\n%s", client, traceback.format_exc())
    return report


def main() -> None:
    from gtm.worker_env import call
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    wanted = os.environ.get("GTM_GUARD_CLIENTS")
    # "auto": every client of this project (Layveo customers come and go; nobody lists them by hand).
    clients = (clients_to_watch(",".join(call("clients").get("clients") or []))
               if (wanted or "").strip().lower() == "auto" else clients_to_watch(wanted))
    if not clients:
        print("No clients to watch: set the GTM_GUARD_CLIENTS repository variable.")
        return
    report = run(clients, call)
    for line in report.checked:
        print(line)
    for name in report.paused:
        print(f"::warning title=Campaign paused::{name} was paused for high bounces or complaints. "
              f"A person must check it, then run gtm guardian-reset.")
    for name in report.throttled:
        print(f"::warning title=Campaign slowed down::{name}'s daily limit was halved.")
    for err in report.errors:
        print(f"::error title=Bounce check failed::{err}")
    if not report.checked and not report.errors:
        print("No live campaigns to check.")
    if report.errors:
        sys.exit(1)


if __name__ == "__main__":
    main()
