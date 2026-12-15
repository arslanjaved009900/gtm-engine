"""Live activity: what the engine is doing right now.

Written to `<client>/autopilot/activity.json` while a job runs, and pushed to the GTM Engine
page by the job's checkpoint, so a person can see which agent is working, how far it has got,
and which outside service it is waiting on (and for how long). A run that has gone quiet, or a
call that is taking minutes, shows up as a blockage instead of a silent "running".

Module-level and thread-safe: providers and agents report without being handed an object.
Nothing happens until `bind()` is called, so tests and the CLI are unaffected.
"""

from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

_lock = threading.RLock()
_path: Path | None = None
_state: dict = {}
_last_write = 0.0
RECENT = 12            # recent steps kept for the page
WRITE_EVERY = 1.0      # seconds between writes (the checkpoint pushes far less often)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _write(force: bool = False) -> None:
    global _last_write
    if _path is None:
        return
    t = time.monotonic()
    if not force and t - _last_write < WRITE_EVERY:
        return
    _last_write = t
    _state["updated_at"] = _now()
    _path.parent.mkdir(parents=True, exist_ok=True)
    tmp = _path.with_suffix(".tmp")
    tmp.write_text(json.dumps(_state, indent=2))
    tmp.replace(_path)                       # a checkpoint never reads a half-written file


def bind(path: Path, job_id: int | str, command: str, campaign: str | None = None) -> None:
    """Start reporting for one job."""
    global _path, _state
    with _lock:
        _path = path
        _state = {"job_id": job_id, "command": command, "state": "running", "started_at": _now(),
                  "campaign": campaign or "", "agent": "", "title": "Starting", "done": None, "total": None,
                  "unit": "", "waiting": None, "calls": {}, "slowest": None, "recent": []}
        _write(force=True)


def finish(ok: bool, note: str = "") -> None:
    global _path
    with _lock:
        if _path is None:
            return
        _state.update(state="done" if ok else "failed", waiting=None, finished_at=_now(), note=note[:500])
        _write(force=True)
        _path = None


def step(agent: str, title: str, campaign: str | None = None, *, total: int | None = None, unit: str = "") -> None:
    """A new piece of work begins: who does it, what it is, and how many items it has."""
    with _lock:
        if _path is None:
            return
        if campaign is not None:
            _state["campaign"] = campaign
        _state.update(agent=agent, title=title, done=0 if total else None, total=total, unit=unit,
                      step_started_at=_now())
        _state["recent"] = ([{"at": _now(), "agent": agent, "text": title,
                              "campaign": _state.get("campaign", "")}] + _state["recent"])[:RECENT]
        _write(force=True)


def progress(done: int, total: int | None = None) -> None:
    with _lock:
        if _path is None:
            return
        _state["done"] = done
        if total is not None:
            _state["total"] = total
        _write()


def note(text: str) -> None:
    """A one-line result worth showing (e.g. '23 leads found')."""
    with _lock:
        if _path is None:
            return
        _state["recent"] = ([{"at": _now(), "agent": _state.get("agent", ""), "text": text,
                              "campaign": _state.get("campaign", "")}] + _state["recent"])[:RECENT]
        _write(force=True)


@contextmanager
def waiting(vendor: str, what: str) -> Iterator[None]:
    """Wrap a call to an outside service: the page shows what we wait on, and for how long."""
    if _path is None:
        yield
        return
    started = time.monotonic()
    with _lock:
        _state["waiting"] = {"vendor": vendor, "what": what, "since": _now()}
        _write(force=True)
    try:
        yield
    finally:
        took = round(time.monotonic() - started, 1)
        with _lock:
            if _path is not None:
                _state["waiting"] = None
                calls = _state.setdefault("calls", {})
                c = calls.setdefault(vendor, {"n": 0, "seconds": 0.0})
                c["n"] += 1
                c["seconds"] = round(c["seconds"] + took, 1)
                slow = _state.get("slowest")
                if not slow or took > slow.get("seconds", 0):
                    _state["slowest"] = {"vendor": vendor, "what": what, "seconds": took}
                _write()
