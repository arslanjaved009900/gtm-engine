"""Layveo's server worker: one always-on process on a Layveo server (`gtm server-worker`).

Every minute it:
  1. reloads the keys and settings saved on the GTM Engine admin page (every KEYS_EVERY seconds), so a key
     added or removed there reaches the server without a restart;
  2. reports a heartbeat to the gtm-engine-worker gateway (Admin → Server workers shows it online; while it
     is online the gateway gives GitHub Actions no jobs, so the two never touch the same client's files);
  3. runs the queued jobs (the agents' work, gtm/jobs.py process()) on a background thread, one at a time;
  4. runs our own sender (gtm/providers/native.py tick()) for every client whose sending engine is Layveo:
     it pulls the client's native/ files, reads replies and bounces, sends what is due and pushes the files
     back;
  5. runs the Deliverability Guardian for every client once an hour (gtm/guard_jobs.py).

A job and a tick never run on the same client at once: each holds that client's lock file
(<state>/locks/<client>.lock). A tick skips a client whose job is running and catches up a minute later.

It signs in to the gateway with GTM_WORKER_TOKEN (see gtm/worker_env.py) and never logs a key, password or
token. SIGTERM / SIGINT stop it after the work in hand: the running job finishes, no new one starts.

    gtm server-worker [--interval 60] [--state /var/lib/layveo-worker]
"""

from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import logging
import os
import signal
import socket
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path

from gtm import jobs
from gtm.config import Settings

log = logging.getLogger("gtm.server_worker")

INTERVAL = 60
KEYS_EVERY = 300
GUARD_EVERY = 3600
MAX_JOBS_PER_LOOP = 10
NATIVE_PREFIX = "native/"


class ClientLocks:
    """One lock file per client, shared by the job thread and the tick loop (and any other process on the
    machine). flock locks belong to an open file, so two opens in one process exclude each other too."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    @contextlib.contextmanager
    def hold(self, client: str, *, wait: bool = True):
        """Yields True with the lock held, or False at once when wait=False and someone else holds it."""
        f = open(self.root / f"{client}.lock", "w")  # noqa: SIM115 - held across the yield, closed below
        try:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
            except BlockingIOError:
                yield False
                return
            try:
                yield True
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
        finally:
            f.close()


def apply_keys(values: dict[str, str], loaded: set[str]) -> set[str]:
    """Put the page's keys into the environment; remove keys that were loaded before and are gone now (a
    revoked key must stop working here too). Returns the names now loaded."""
    for name in loaded - set(values):
        if name != "ANTHROPIC_API_KEY":
            os.environ.pop(name, None)
    for name, value in values.items():
        if name != "ANTHROPIC_API_KEY":
            os.environ[name] = value
    # The shared Claude key goes where gtm/jobs.py looks for it; each job then sets ANTHROPIC_API_KEY to the
    # client's own key or this one, so a reload never changes the key under a running job.
    jobs._SHARED_CLAUDE_KEY = values.get("ANTHROPIC_API_KEY", "")
    return set(values)


def _version() -> str:
    return os.environ.get("LAYVEO_WORKER_VERSION", "")[:40]


class ServerWorker:
    def __init__(self, call: Callable[..., dict], state: Path, *, interval: float = INTERVAL,
                 fetch_keys: Callable[[], dict[str, str]] | None = None,
                 process: Callable[[dict, Callable[..., dict]], bool] = jobs.process,
                 make_sender: Callable[[str, Settings], object] | None = None,
                 guard: Callable[[list[str], Callable[..., dict]], object] | None = None,
                 clock: Callable[[], float] = time.monotonic, name: str = ""):
        self.call, self.state, self.interval = call, Path(state), interval
        self.state.mkdir(parents=True, exist_ok=True)
        self.locks = ClientLocks(self.state / "locks")
        self.fetch_keys = fetch_keys
        self.process, self.clock = process, clock
        self.make_sender = make_sender or _native_sender
        self.guard = guard or _run_guard
        self.name = name or socket.gethostname()
        self.stop = threading.Event()
        self.loaded: set[str] = set()
        self._keys_at = self._guard_at = None
        self._job_thread: threading.Thread | None = None
        self.stats = {"loops": 0, "jobs": 0, "ticks": 0, "sent": 0, "errors": 0}

    # ----- one loop ---------------------------------------------------------------------------------
    def loop_once(self) -> None:
        self.stats["loops"] += 1
        self._refresh_keys()
        self._heartbeat()
        self._start_jobs()
        self._tick_all()
        self._maybe_guard()

    def _refresh_keys(self) -> None:
        if self.fetch_keys is None:
            return
        now = self.clock()
        if self._keys_at is not None and now - self._keys_at < KEYS_EVERY:
            return
        try:
            self.loaded = apply_keys(self.fetch_keys(), self.loaded)
            self._keys_at = now
            log.info("Loaded %d keys and settings from the GTM Engine page.", len(self.loaded))
        except (Exception, SystemExit) as exc:  # noqa: BLE001 - keep the old keys and try again next loop
            self.stats["errors"] += 1
            log.warning("Could not reload keys: %s", exc)

    def _heartbeat(self) -> None:
        busy = bool(self._job_thread and self._job_thread.is_alive())
        try:
            self.call("heartbeat", worker=self.name, version=_version(), busy=busy, stats=dict(self.stats))
        except (Exception, SystemExit) as exc:  # noqa: BLE001
            self.stats["errors"] += 1
            log.warning("Heartbeat failed: %s", exc)

    # ----- jobs ---------------------------------------------------------------------------------------
    def _start_jobs(self) -> None:
        if self.stop.is_set() or (self._job_thread and self._job_thread.is_alive()):
            return
        self._job_thread = threading.Thread(target=self.run_jobs, name="jobs", daemon=True)
        self._job_thread.start()

    def run_jobs(self) -> int:
        """Claim and run queued jobs until the queue is empty (at most MAX_JOBS_PER_LOOP)."""
        done = 0
        for _ in range(MAX_JOBS_PER_LOOP):
            if self.stop.is_set():
                break
            try:
                claimed = self.call("next_job")
            except (Exception, SystemExit) as exc:  # noqa: BLE001
                self.stats["errors"] += 1
                log.warning("Could not claim a job: %s", exc)
                break
            job = claimed.get("job")
            if not job:
                break
            if not jobs.apply_budget(job, claimed.get("budget"), self.call):
                continue
            client = str(job.get("client", ""))
            with self.locks.hold(client):
                try:
                    self.process(job, self.call)
                except (Exception, SystemExit) as exc:  # noqa: BLE001 - process() reports its own failures
                    self.stats["errors"] += 1
                    log.error("Job %s crashed: %s", job.get("id"), exc)
            done += 1
            self.stats["jobs"] += 1
        return done

    # ----- our own sender ---------------------------------------------------------------------------
    def native_clients(self) -> list[str]:
        try:
            names = self.call("native_clients").get("clients") or []
        except (Exception, SystemExit) as exc:  # noqa: BLE001
            self.stats["errors"] += 1
            log.warning("Could not list the clients that send through Layveo: %s", exc)
            return []
        return [c for c in names if isinstance(c, str) and jobs.CLIENT_RE.match(c)]

    def _tick_all(self) -> None:
        for client in self.native_clients():
            if self.stop.is_set():
                return
            with self.locks.hold(client, wait=False) as got:
                if not got:
                    log.info("%s: a job is running; sending resumes next minute.", client)
                    continue
                try:
                    self.tick_client(client)
                except (Exception, SystemExit) as exc:  # noqa: BLE001 - one client must not stop the others
                    self.stats["errors"] += 1
                    log.error("Sending for %s failed: %s", client, exc)

    def tick_client(self, client: str) -> dict:
        """Pull the client's native/ files, read and send, push what changed."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            files = self.call("pull", client=client, prefix=NATIVE_PREFIX).get("files") or []
            before = jobs.write_files(root, client, [f for f in files
                                                     if str(f.get("path", "")).startswith(NATIVE_PREFIX)])
            settings = dataclasses.replace(Settings(), data_dir=root)
            sender = self.make_sender(client, settings)
            if sender is None:
                log.info("%s: sends through Layveo but has no mailboxes yet.", client)
                return {}
            counts = sender.tick()
            changed = [f for f in jobs.changed_files(root, client, before)
                       if f["path"].startswith(NATIVE_PREFIX) and not f["path"].endswith((".lock", ".tmp"))]
            if changed:
                self.call("push", client=client, files=changed)
        self.stats["ticks"] += 1
        self.stats["sent"] += int(counts.get("sent", 0))
        if any(counts.get(k) for k in ("sent", "replies", "bounces", "errors")):
            log.info("%s: %s", client, ", ".join(f"{k} {v}" for k, v in counts.items() if v))
        return counts

    # ----- the hourly bounce check --------------------------------------------------------------------
    def _maybe_guard(self) -> None:
        now = self.clock()
        if self._guard_at is not None and now - self._guard_at < GUARD_EVERY:
            return
        self._guard_at = now
        try:
            clients = [c for c in (self.call("clients").get("clients") or []) if jobs.CLIENT_RE.match(str(c))]
        except (Exception, SystemExit) as exc:  # noqa: BLE001
            self.stats["errors"] += 1
            log.warning("Could not list clients for the bounce check: %s", exc)
            return
        for client in clients:
            if self.stop.is_set():
                return
            with self.locks.hold(client, wait=False) as got:
                if got:
                    self.guard([client], self.call)

    # ----- run ----------------------------------------------------------------------------------------
    def run(self) -> None:
        log.info("Layveo server worker %s started; checking every %ss.", self.name, int(self.interval))
        while not self.stop.is_set():
            started = self.clock()
            try:
                self.loop_once()
            except Exception:
                self.stats["errors"] += 1
                log.exception("Loop failed; trying again next minute.")
            self.stop.wait(max(1.0, self.interval - (self.clock() - started)))
        if self._job_thread and self._job_thread.is_alive():
            log.info("Stopping: waiting for the running job to finish.")
            self._job_thread.join()
        log.info("Layveo server worker stopped.")


def _native_sender(client: str, settings: Settings):
    from gtm.providers.factory import native_sender
    return native_sender(client, settings)


def _run_guard(clients: list[str], call: Callable[..., dict]):
    from gtm.guard_jobs import run
    report = run(clients, call)
    for line in report.paused + report.throttled:
        log.info("Guardian: %s", line)
    for line in report.errors:
        log.warning("Guardian: %s", line)
    return report


def main(interval: float = INTERVAL, state: str = "") -> None:
    from gtm.worker_env import call, fetch
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    if not os.environ.get("GTM_WORKER_TOKEN") or not os.environ.get("GTM_WORKER_URL"):
        raise SystemExit("Set GTM_WORKER_TOKEN and GTM_WORKER_URL (see deploy/server/README.md).")
    worker = ServerWorker(call, Path(state or os.environ.get("LAYVEO_WORKER_STATE") or "/var/lib/layveo-worker"),
                          interval=interval, fetch_keys=fetch)

    def _stop(signum, _frame):
        log.info("Got signal %s: finishing the work in hand.", signum)
        worker.stop.set()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    worker.run()


if __name__ == "__main__":
    main()
