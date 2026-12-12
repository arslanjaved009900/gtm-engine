"""Append-only event log: every agent action that touches leads, credits or sending.

Events always go to a local JSON-lines file per client. When SUPABASE_URL and
SUPABASE_SERVICE_ROLE_KEY are set they are also inserted into the `gtm_events`
table (see sql/001_gtm_events.sql). A Supabase failure is logged and never stops
the run: the local file is the source of truth and can be re-synced.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Protocol

import httpx2 as httpx

from gtm.leads import now

log = logging.getLogger(__name__)


class EventLog(Protocol):
    def emit(self, type: str, *, client: str, campaign: str | None = None, actor: str = "",
             data: dict[str, Any] | None = None) -> None: ...


def _event(type: str, client: str, campaign: str | None, actor: str, data: dict | None) -> dict:
    return {"ts": now(), "client": client, "campaign": campaign, "type": type, "actor": actor,
            "data": data or {}}


class JsonlEventLog:
    def __init__(self, data_dir: Path):
        self.data_dir = data_dir

    def emit(self, type, *, client, campaign=None, actor="", data=None) -> None:
        path = self.data_dir / client / "events.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as f:
            f.write(json.dumps(_event(type, client, campaign, actor, data)) + "\n")


class SupabaseEventLog:
    def __init__(self, url: str, key: str, table: str = "gtm_events", http: httpx.Client | None = None):
        self.endpoint = f"{url.rstrip('/')}/rest/v1/{table}"
        self.http = http or httpx.Client(timeout=10)
        self.headers = {"apikey": key, "Authorization": f"Bearer {key}",
                        "Content-Type": "application/json", "Prefer": "return=minimal"}

    def emit(self, type, *, client, campaign=None, actor="", data=None) -> None:
        try:
            r = self.http.post(self.endpoint, headers=self.headers,
                               json=_event(type, client, campaign, actor, data))
            if r.status_code >= 300:
                log.warning("Supabase event insert failed (%s): %s", r.status_code, r.text[:200])
        except httpx.HTTPError as e:
            log.warning("Supabase event insert failed: %s", e)


class MultiEventLog:
    def __init__(self, *logs: EventLog):
        self.logs = logs

    def emit(self, type, *, client, campaign=None, actor="", data=None) -> None:
        for sink in self.logs:
            sink.emit(type, client=client, campaign=campaign, actor=actor, data=data)


def default_event_log(data_dir: Path) -> EventLog:
    local = JsonlEventLog(data_dir)
    url, key = os.environ.get("SUPABASE_URL"), os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
    return MultiEventLog(local, SupabaseEventLog(url, key)) if url and key else local
