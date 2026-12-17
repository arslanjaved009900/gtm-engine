"""The Layveo server worker: jobs, sending for Layveo-sending clients, locks, keys and the heartbeat."""

import os
import threading

from gtm import jobs
from gtm.server_worker import ClientLocks, ServerWorker, apply_keys


class Gateway:
    """A fake gtm-engine-worker gateway with one client's files in memory."""

    def __init__(self, files=None, queue=(), native=("acme",)):
        self.files = {"acme": dict(files or {})}
        self.queue, self.native = list(queue), list(native)
        self.calls, self.finished, self.beats = [], [], []

    def __call__(self, action, **body):
        self.calls.append((action, body))
        if action == "heartbeat":
            self.beats.append(body)
            return {"ok": True}
        if action == "next_job":
            return {"job": self.queue.pop(0) if self.queue else None, "budget": None}
        if action == "native_clients":
            return {"clients": self.native}
        if action == "clients":
            return {"clients": list(self.files)}
        if action == "pull":
            prefix = body.get("prefix", "")
            return {"files": [{"path": p, "content": c} for p, c in self.files.get(body["client"], {}).items()
                              if p.startswith(prefix)]}
        if action == "push":
            self.files.setdefault(body["client"], {}).update({f["path"]: f["content"] for f in body["files"]})
            return {"ok": True}
        if action == "finish":
            self.finished.append(body)
            return {"ok": True}
        raise AssertionError(action)


class FakeSender:
    """Stands in for NativeSender: reads its state file and writes a new one."""

    def __init__(self, folder):
        self.folder = folder

    def tick(self):
        p = self.folder / "mailboxes.json"
        n = int(p.read_text()) if p.exists() else 0
        p.write_text(str(n + 1))
        (self.folder / ".lock").write_text("")
        return {"sent": 1, "read": 0, "replies": 0, "bounces": 0, "errors": 0}


def make(tmp_path, gw, **kw):
    def sender(client, settings):
        folder = settings.data_dir / client / "native"
        folder.mkdir(parents=True, exist_ok=True)
        return FakeSender(folder)
    return ServerWorker(gw, tmp_path / "state", make_sender=sender, guard=lambda c, call: None, **kw)


def test_a_tick_pulls_only_native_files_sends_and_pushes_back(tmp_path):
    gw = Gateway({"native/mailboxes.json": "4", "leads.jsonl": "big"})
    w = make(tmp_path, gw)
    counts = w.tick_client("acme")
    assert counts["sent"] == 1 and gw.files["acme"]["native/mailboxes.json"] == "5"
    pull = next(b for a, b in gw.calls if a == "pull")
    assert pull["prefix"] == "native/"
    push = next(b for a, b in gw.calls if a == "push")
    assert [f["path"] for f in push["files"]] == ["native/mailboxes.json"]     # no lock files, nothing else


def test_a_loop_beats_runs_jobs_and_sends(tmp_path, monkeypatch):
    ran = []
    gw = Gateway(queue=[{"id": 1, "client": "acme", "command": "autopilot"}])
    w = make(tmp_path, gw, process=lambda job, call: ran.append(job["id"]) or True)
    w.loop_once()
    w._job_thread.join(5)
    assert ran == [1] and gw.beats and gw.beats[0]["worker"]
    assert w.stats["ticks"] == 1 and w.stats["sent"] == 1 and w.stats["jobs"] == 1


def test_a_tick_skips_a_client_whose_job_is_running(tmp_path):
    gw = Gateway({"native/mailboxes.json": "0"})
    started, release = threading.Event(), threading.Event()

    def slow(job, call):
        started.set()
        release.wait(5)
        return True
    gw.queue.append({"id": 2, "client": "acme", "command": "autopilot"})
    w = make(tmp_path, gw, process=slow)
    w._start_jobs()
    assert started.wait(5)
    w._tick_all()
    assert w.stats["ticks"] == 0 and gw.files["acme"]["native/mailboxes.json"] == "0"
    release.set()
    w._job_thread.join(5)
    w._tick_all()
    assert w.stats["ticks"] == 1


def test_locks_exclude_each_other_in_one_process(tmp_path):
    locks = ClientLocks(tmp_path)
    with locks.hold("acme") as a:
        with locks.hold("acme", wait=False) as b:
            assert a is True and b is False
        with locks.hold("other", wait=False) as c:
            assert c is True


def test_bad_client_names_from_the_gateway_are_ignored(tmp_path):
    w = make(tmp_path, Gateway(native=["acme", "../etc", "Bad Name"]))
    assert w.native_clients() == ["acme"]


def test_keys_are_loaded_and_removed_and_the_claude_key_stays_out_of_the_environment(monkeypatch):
    monkeypatch.delenv("MAILBOXES_ACME", raising=False)
    monkeypatch.setattr(jobs, "_SHARED_CLAUDE_KEY", "")
    loaded = apply_keys({"MAILBOXES_ACME": "[]", "ANTHROPIC_API_KEY": "sk-shared"}, set())
    assert os.environ["MAILBOXES_ACME"] == "[]" and jobs._SHARED_CLAUDE_KEY == "sk-shared"
    apply_keys({}, loaded)
    assert "MAILBOXES_ACME" not in os.environ and jobs._SHARED_CLAUDE_KEY == ""


def test_a_failing_gateway_never_stops_the_loop(tmp_path):
    def broken(action, **body):
        raise SystemExit("Worker gateway refused: 500")
    w = make(tmp_path, broken)
    w.loop_once()
    if w._job_thread:
        w._job_thread.join(5)
    assert w.stats["errors"] >= 2


def test_the_hourly_bounce_check_runs_once_an_hour(tmp_path):
    seen = []
    now = {"t": 0.0}
    gw = Gateway(native=[])
    w = ServerWorker(gw, tmp_path / "s", guard=lambda clients, call: seen.append(clients), clock=lambda: now["t"])
    w._maybe_guard()
    w._maybe_guard()
    now["t"] += 3601
    w._maybe_guard()
    assert seen == [["acme"], ["acme"]]


def test_the_server_token_is_used_instead_of_github(monkeypatch):
    from gtm import worker_env
    monkeypatch.setenv("GTM_WORKER_TOKEN", "lvw_secret")
    monkeypatch.setattr(worker_env, "_oidc_token", lambda: (_ for _ in ()).throw(AssertionError("no OIDC")))
    assert worker_env._bearer() == "lvw_secret"
    monkeypatch.delenv("GTM_WORKER_TOKEN")
    monkeypatch.setattr(worker_env, "_oidc_token", lambda: "github-jwt")
    assert worker_env._bearer() == "github-jwt"


def test_a_client_with_only_mailboxes_sends_through_layveo(monkeypatch):
    from gtm.providers.factory import sender_mode
    for name in ("GTM_SENDER", "GTM_SENDER_ACME", "INSTANTLY_API_KEY", "INSTANTLY_API_KEY_ACME", "MAILBOXES",
                 "MAILBOXES_ACME"):
        monkeypatch.delenv(name, raising=False)
    assert sender_mode("acme") == "instantly"              # nothing set up: as before
    monkeypatch.setenv("MAILBOXES_ACME", "[]")
    assert sender_mode("acme") == "native"                 # only its own mailboxes: Layveo
    monkeypatch.setenv("INSTANTLY_API_KEY_ACME", "k")
    assert sender_mode("acme") == "instantly"              # an Instantly key and no choice: unchanged
    monkeypatch.setenv("GTM_SENDER_ACME", "native")
    assert sender_mode("acme") == "native"                 # a saved choice wins
