"""Layveo Mailboxes (white-labelled InboxKit): warmup scores and mailbox status for bought mailboxes.

Mailboxes bought through the app arrive in MAILBOXES_<CLIENT> as ordinary password mailboxes with
`"source": "layveo"` and their InboxKit `inboxkit_uid`. They send through our own sender like any other. This
module only reads InboxKit, never buys or changes anything, and never stops a run when InboxKit is down:

  - warmup: GET /v1/api/warmup/details?uid=... -> subscription {status, cached_stats.health_score, ...}.
    The health score (0-100) becomes the mailbox's `warmup_score` in native/mailboxes.json, which the Guardian's
    preflight reads through NativeSender.list_accounts() (it refuses mailboxes under 85, and those without a
    score). A warmup still `pending_activation` has no score yet; the old one is kept.
  - status: POST /v1/api/mailboxes/status {uids} -> each mailbox's InboxKit status, kept as `provider_status`;
    a mailbox InboxKit reports as suspended, failed, cancelled or deleted gets a warning in mailbox_health().

Needs INBOXKIT_API_KEY (the platform's) and the client's InboxKit workspace in `inboxkit.json`
({workspace_uid}, written by the app on the first purchase). Each mailbox is read at most every
CHECK_EVERY_HOURS. Base https://api.inboxkit.com, `Authorization: Bearer <key>`, `X-Workspace-Id`.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from pathlib import Path

from gtm.providers.base import ProviderError
from gtm.providers.http import JsonClient

log = logging.getLogger(__name__)
BASE_URL = "https://api.inboxkit.com"
ENDPOINTS = {"warmup": "/v1/api/warmup/details", "status": "/v1/api/mailboxes/status"}
CHECK_EVERY_HOURS = 6


class InboxKit:
    def __init__(self, api_key: str, workspace_uid: str, client: JsonClient | None = None):
        headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json",
                   **({"X-Workspace-Id": workspace_uid} if workspace_uid else {})}
        self.api = client or JsonClient(BASE_URL, headers, vendor="InboxKit", retries=2)

    def warmup(self, uid: str) -> dict | None:
        """The mailbox's warmup subscription, or None when it has none (404)."""
        try:
            data = self.api.request("GET", ENDPOINTS["warmup"], params={"uid": uid})
        except ProviderError as exc:
            if "-> 404" in str(exc):
                return None
            raise
        sub = (data or {}).get("subscription") if isinstance(data, dict) else None
        return sub if isinstance(sub, dict) else None

    def statuses(self, uids: list[str]) -> dict[str, str]:
        out: dict[str, str] = {}
        for i in range(0, len(uids), 100):
            data = self.api.request("POST", ENDPOINTS["status"], json={"uids": uids[i:i + 100], "page": 1,
                                                                       "limit": 100})
            for m in (data or {}).get("mailboxes") or [] if isinstance(data, dict) else []:
                if m.get("uid"):
                    out[str(m["uid"])] = str(m.get("status") or "")
        return out


def workspace_uid(client_dir: Path) -> str:
    try:
        data = json.loads((client_dir / "inboxkit.json").read_text())
    except (OSError, ValueError):
        return ""
    return str(data.get("workspace_uid") or "") if isinstance(data, dict) else ""


def _score(sub: dict) -> int | None:
    stats = sub.get("cached_stats") or {}
    value = stats.get("health_score") if isinstance(stats, dict) else None
    try:
        return round(float(value)) if value is not None else None
    except (TypeError, ValueError):
        return None


def sync(sender, client: str, *, api: InboxKit | None = None, force: bool = False) -> dict:
    """Bring warmup scores and InboxKit status of the client's bought mailboxes into native/mailboxes.json.
    Returns counts; never raises (InboxKit being down must not stop a run)."""
    boxes = [b for b in getattr(sender, "boxes", {}).values() if getattr(b, "inboxkit_uid", "")]
    out = {"checked": 0, "scores": 0, "errors": 0}
    if not boxes:
        return out
    if api is None:
        from gtm.providers.factory import optional_secret
        key = optional_secret("INBOXKIT_API_KEY", client)
        ws = workspace_uid(sender.dir.parent)
        if not key or not ws:
            out["skipped"] = "no INBOXKIT_API_KEY" if not key else "no InboxKit workspace in inboxkit.json"
            return out
        api = InboxKit(key, ws)
    t = sender.clock()
    state = sender._boxstate()
    due = [b for b in boxes if force or not state.get(b.email, {}).get("warmup_checked_at")
           or datetime.fromisoformat(state[b.email]["warmup_checked_at"]) + timedelta(hours=CHECK_EVERY_HOURS) <= t]
    if not due:
        return out
    try:
        statuses = api.statuses([b.inboxkit_uid for b in due])
    except Exception as exc:  # noqa: BLE001 - status is a nicety
        log.warning("InboxKit mailbox status unavailable: %s", exc)
        statuses = {}
        out["errors"] += 1
    updates: dict[str, dict] = {}
    for b in due:
        u: dict = {}
        if b.inboxkit_uid in statuses:
            u["provider_status"] = statuses[b.inboxkit_uid]
        try:
            sub = api.warmup(b.inboxkit_uid)
        except Exception as exc:  # noqa: BLE001 - one mailbox failing must not stop the others
            log.warning("InboxKit warmup for %s unavailable: %s", b.email, exc)
            out["errors"] += 1
            if u:
                updates[b.email] = u
            continue
        out["checked"] += 1
        u["warmup_checked_at"] = t.isoformat()
        if sub is None:
            u["warmup_status"] = "none"
        else:
            u["warmup_status"] = str(sub.get("status") or "")
            score = _score(sub)
            if score is not None:
                u["warmup_score"] = score
                out["scores"] += 1
        updates[b.email] = u
    if updates:
        with sender._locked():                         # the send worker writes the same file
            state = sender._boxstate()
            for email, u in updates.items():
                state.setdefault(email, {}).update(u)
            sender._save_boxstate(state)
    return out
