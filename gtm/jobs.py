"""Run the jobs queued on the GTM Engine (app.layveo.com/gtm-engine).

The page stores each client's folder (intake.yaml, brain/v1.json, status.json, ...) in the
database and queues jobs. This runner, inside GitHub Actions, claims one job at a time through
the gtm-engine-worker gateway, downloads that client's folder into a temporary data directory,
runs the step, writes a readable copy of the new document next to it (vN.md), uploads every
changed file and marks the job done or failed with a plain-language note.

    python -m gtm.jobs          # runs until the queue is empty (max 10 jobs per run)
"""

from __future__ import annotations

import dataclasses
import logging
import os
import re
import tempfile
import threading
import traceback
from pathlib import Path
from typing import Callable

from gtm import activity
from gtm.config import Settings, secret
from gtm.store import ClientStore, GateError

log = logging.getLogger(__name__)

PATH_RE = re.compile(r"^[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*$")
CLIENT_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
MAX_JOBS = 10
RUN_MINUTES = 75    # an autopilot job takes up to 35 minutes; the workflow allows 120


def safe_path(path: str) -> bool:
    return bool(PATH_RE.match(path)) and not any(part in (".", "..") for part in path.split("/"))


def write_files(root: Path, client: str, files: list[dict]) -> dict[str, str]:
    """Write a client's files under root/client. Returns path -> content as written."""
    base = root / client
    written = {}
    for f in files:
        path, content = f.get("path", ""), f.get("content")
        if not safe_path(path) or not isinstance(content, str):
            log.warning("Skipping unsafe file %r", path)
            continue
        target = base / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
        written[path] = content
    return written


def changed_files(root: Path, client: str, before: dict[str, str]) -> list[dict]:
    base = root / client
    out = []
    for p in sorted(base.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(base).as_posix()
        if not safe_path(rel):
            continue
        try:
            text = p.read_text()
        except UnicodeDecodeError:
            continue
        if before.get(rel) != text:
            out.append({"path": rel, "content": text})
    return out


CHECKPOINT_SECONDS = 45


class Checkpoint:
    """Push the client's changed files to the page every couple of minutes while a job runs,
    so long runs show their progress (leads found, stages reached) and a run that dies
    part way keeps what it did. The final push after the job sends whatever is left."""

    def __init__(self, root: Path, client: str, before: dict[str, str], call: Callable[..., dict],
                 every: float = CHECKPOINT_SECONDS):
        self.root, self.client, self.sent, self.call, self.every = root, client, dict(before), call, every
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def flush(self) -> int:
        with self._lock:
            files = changed_files(self.root, self.client, self.sent)
            if files:
                self.call("push", client=self.client, files=files)
                self.sent.update({f["path"]: f["content"] for f in files})
            return len(files)

    def _loop(self) -> None:
        while not self._stop.wait(self.every):
            try:
                n = self.flush()
                if n:
                    log.info("Saved progress: %d file(s) pushed to the page.", n)
            except (Exception, SystemExit) as exc:  # noqa: BLE001 - a checkpoint must never stop the job
                log.warning("Could not save progress mid-run: %s", exc)

    def start(self) -> "Checkpoint":
        if self.every > 0:
            self._thread = threading.Thread(target=self._loop, name="checkpoint", daemon=True)
            self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=30)


def write_review(store: ClientStore, doc: str, campaign: str | None = None) -> None:
    """Save a readable vN.md beside the newest vN.json of a document."""
    from gtm import render
    from gtm.schemas import BusinessBrain, CampaignICP, Critique, GeneralICP, Sequence
    versions = store.versions(doc, campaign)
    if not versions:
        return
    v = versions[-1]
    if doc == "brain":
        md = render.brain_md(store.load("brain", BusinessBrain))
    elif doc == "general_icp":
        md = render.general_icp_md(store.load("general_icp", GeneralICP))
    elif doc == "campaign_icp":
        md = render.campaign_icp_md(store.load("campaign_icp", CampaignICP, campaign=campaign))
    elif doc == "sequence":
        critique = None
        if store.versions("critique", campaign):
            critique = store.load("critique", Critique, campaign=campaign)
        md = render.sequence_md(store.load("sequence", Sequence, campaign=campaign), critique)
    else:
        return
    (store.doc_dir(doc, campaign) / f"v{v}.md").write_text(md)


CAMPAIGN_STEPS = {"campaign_icp", "write", "build_list", "qualify", "research", "launch", "activate", "guard"}


def run_step(job: dict, store: ClientStore, pipe) -> str:
    """Run one job's step. Returns a short note for the page."""
    command, campaign = job["command"], job.get("campaign")
    if command in CAMPAIGN_STEPS and not campaign:
        raise ValueError("This step needs a campaign.")
    if command == "intake":
        v = pipe.intake()
        write_review(store, "brain")
        return f"Business profile version {v} is ready to review."
    if command == "general_icp":
        v = pipe.general_icp()
        write_review(store, "general_icp")
        return f"Ideal customer version {v} is ready to review."
    if command == "campaign_icp":
        v = pipe.campaign_icp(campaign)
        write_review(store, "campaign_icp", campaign)
        return f"Campaign target version {v} is ready to review."
    if command == "write":
        r = pipe.write_copy(campaign)
        write_review(store, "sequence", campaign)
        verdict = "passed the quality check" if r.verdict.passed else \
            "did not fully pass the quality check: " + "; ".join(r.verdict.reasons)
        return f"Emails version {r.sequence_version} written in {r.rounds} round(s) and {verdict}."
    if command == "build_list":
        _need_keys(pipe, "APOLLO_API_KEY", "INSTANTLY_API_KEY")
        r = pipe.build_list(campaign, int(job.get("limit") or 100))
        return (f"Found {r.added} new people, {r.verified} with verified emails. "
                f"Data credits used {r.credits_spent}, {r.credits_left} left.")
    if command == "qualify":
        r = pipe.qualify(campaign)
        return f"Scored {r.assessed} leads: {r.qualified} fit the campaign, {r.rejected} did not."
    if command == "research":
        r = pipe.research(campaign)
        return (f"Researched {r.accounts} companies for {r.leads} leads: {r.with_research} with a sourced "
                f"first line, {r.fallbacks} with the safe fallback.")
    if command in ("launch", "activate"):
        _need_keys(pipe, "INSTANTLY_API_KEY")
        r = pipe.launch(campaign, activate=command == "activate")
        return (f"Instantly campaign {'created' if r.created else 'updated'}: {r.uploaded} leads uploaded, "
                f"{r.decision.daily_limit} emails per inbox per day. "
                + ("Sending has started." if r.activated else "It is paused until activated."))
    if command == "guard":
        _need_keys(pipe, "INSTANTLY_API_KEY")
        d = pipe.guard(campaign)
        return f"Deliverability check: {d.action} (limit {d.daily_limit}/inbox). " + "; ".join(d.reasons)
    if command in ("autopilot", "plan"):
        from gtm.autopilot import Autopilot, load_settings
        cfg = load_settings(store)
        credit_usd_left = job.get("credit_usd_left")      # the customer's credits, as USD of cost
        if command == "plan":
            cfg = cfg.model_copy(update={"enabled": True})
            ap = Autopilot(pipe, cfg, getattr(pipe, "missing_keys", []), credit_usd_left=credit_usd_left)
            ap.plan()
            ap._save()
            return ap.report.note()
        ap = Autopilot(pipe, cfg, getattr(pipe, "missing_keys", []), credit_usd_left=credit_usd_left)
        report = ap.run()
        for name in ap.campaigns():                    # readable vN.md for the page
            for doc in ("campaign_icp", "sequence"):
                if store.versions(doc, name):
                    write_review(store, doc, name)
        return "Autopilot: " + report.note()
    raise ValueError(f"Unknown step {command!r}.")


# Treg's parts of the pipeline and the rate-card item each one's cost is reported under.
TREG_ITEMS = (("source", "people_search"), ("companies", "company_facts"), ("enrichers", "email_find"))


def _treg_items(pipe) -> dict[str, float]:
    """Treg's charges this job by action (people search, company facts, email finding), in USD."""
    providers, out = getattr(pipe, "providers", None), {}
    if providers is None:
        return out
    for attr, item in TREG_ITEMS:
        value = getattr(providers, attr, None)
        parts = (value or []) if attr == "enrichers" else [value]
        usd = sum(int(getattr(p, "spent_micro", 0) or 0) for p in parts if p is not None) / 1_000_000
        if usd > 0:
            out[item] = out.get(item, 0.0) + usd
    return out


def _claude_items(llm) -> dict[str, float]:
    """Claude's cost this job by model; whatever isn't split by model is reported under ""."""
    total = float(getattr(llm, "cost_usd", 0) or 0)
    out: dict[str, float] = {}
    for key, usd in (getattr(llm, "cost_by_task", None) or {}).items():
        model = str(key).rsplit("/", 1)[-1]
        out[model] = out.get(model, 0.0) + float(usd)
    rest = total - sum(out.values())
    if rest > 1e-6:
        out[""] = out.get("", 0.0) + rest
    return out


def _spend_rows(job: dict, client: str, source: str, items: dict[str, float]) -> list[dict]:
    """One spend row per model or action, so each can be priced on its own rate."""
    return [{"client": client, "campaign": job.get("campaign") or "", "job_id": job["id"], "source": source,
             "item": item, "usd": round(usd, 6), "detail": job["command"]}
            for item, usd in sorted(items.items()) if round(usd, 6) > 0]


def _need_keys(pipe, *names: str) -> None:
    missing = [n for n in names if n in (getattr(pipe, "missing_keys", None) or [])]
    if missing:
        raise ValueError("Add " + " and ".join(missing) + " on the GTM Engine page first.")


def explain(exc: BaseException) -> str:
    if isinstance(exc, GateError):
        return "Waiting for an approval first. " + str(exc).split(" Review it")[0]
    if type(exc).__name__ == "LaunchError":
        return "Launch stopped: " + str(exc)
    if isinstance(exc, FileNotFoundError):
        return "Something this step needs is missing: " + str(exc)
    name = type(exc).__name__
    if "Authentication" in name or "PermissionDenied" in name:
        return "The Claude API key was refused. Check it on the GTM Engine page."
    if "credit balance is too low" in str(exc):
        return "The Anthropic account is out of credit. Top it up in the Claude Console (Plans & Billing)."
    if "RateLimit" in name:
        return "Claude is busy or the account is out of credit. Try again later."
    return f"{name}: {exc}"


def _default_pipeline(store: ClientStore, settings: Settings):
    from gtm.events import JsonlEventLog
    from gtm.llm_fallback import make_llm
    from gtm.pipeline import Pipeline
    from gtm.providers.factory import build_providers
    built = build_providers(store.client, settings)
    pipe = Pipeline(store, make_llm(settings, store.client), settings, providers=built.providers,
                    events=JsonlEventLog(settings.data_dir))
    pipe.missing_keys = built.missing
    return pipe


_SHARED_CLAUDE_KEY = os.environ.get("ANTHROPIC_API_KEY", "")


def process(job: dict, call: Callable[..., dict], make_pipeline=_default_pipeline) -> bool:
    client = job["client"]
    if not CLIENT_RE.match(client):
        call("finish", job=job["id"], ok=False, log="Bad client name.")
        return False
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        before = write_files(root, client, call("pull", client=client).get("files") or [])
        # The Treg ledger lives in the client's folder so the cost rule carries over between runs.
        settings = dataclasses.replace(Settings(), data_dir=root, treg_ledger_file=root / client / "treg_ledger.json")
        store = ClientStore(root, client)
        ok, note, pipe = True, "", None
        activity.bind(root / client / "autopilot" / "activity.json", job["id"], job["command"], job.get("campaign"))
        checkpoint = Checkpoint(root, client, before, call).start()
        try:
            # The Claude key may be saved for this client only (ANTHROPIC_API_KEY_<CLIENT>).
            os.environ["ANTHROPIC_API_KEY"] = _SHARED_CLAUDE_KEY
            os.environ["ANTHROPIC_API_KEY"] = secret("ANTHROPIC_API_KEY", client)
            pipe = make_pipeline(store, settings)
            note = run_step(job, store, pipe)
            notice = getattr(getattr(pipe, "llm", None), "notice", "")
            if isinstance(notice, str) and notice and notice not in note:
                note = f"{note} {notice}." if note else f"{notice}."
        except Exception as exc:  # noqa: BLE001 - every failure is reported on the page
            ok, note = False, explain(exc)
            log.error("Job %s failed:\n%s", job["id"], traceback.format_exc())
        activity.finish(ok, note)
        checkpoint.stop()
        checkpoint.flush()
        treg_rows = _spend_rows(job, client, "treg", _treg_items(pipe))
        if treg_rows:
            try:
                call("spend", rows=treg_rows)
            except SystemExit as exc:  # spend reporting must never fail the job
                log.warning("Could not record Treg spend: %s", exc)
        cost = float(getattr(getattr(pipe, "llm", None), "cost_usd", 0) or 0)
        if cost > 0:
            try:
                call("spend", rows=_spend_rows(job, client, "claude", _claude_items(getattr(pipe, "llm", None))))
            except SystemExit as exc:  # spend reporting must never fail the job
                log.warning("Could not record spend: %s", exc)
            note += f" Claude cost about ${cost:.2f}."
            by_task = getattr(pipe.llm, "cost_by_task", None)
            if by_task:   # where the money went, most expensive first
                note += " By task: " + ", ".join(f"{k} ${v:.2f}" for k, v in by_task.most_common(6)) + "."
        call("finish", job=job["id"], ok=ok, log=note)
        log.info("Job %s (%s %s %s): %s", job["id"], client, job.get("campaign") or "", job["command"], note)
        return ok


def apply_budget(job: dict, budget: dict | None, call: Callable[..., dict]) -> bool:
    """Attach what the customer's credits still cover to the job. A client that may not run
    (out of credits, over a cap, suspended) has its job stopped with the reason. No budget
    (an older gateway, or an agency client) leaves the engine's own spending limits in charge."""
    if not budget:
        return True
    if budget.get("allowed") is False:
        call("finish", job=job["id"], ok=False, log="Not started: " + (budget.get("reason") or "no credits left."))
        log.info("Job %s not started: %s", job["id"], budget.get("reason"))
        return False
    if budget.get("usd_left") is not None:
        job["credit_usd_left"] = float(budget["usd_left"])
    return True


def main() -> None:
    from gtm.worker_env import call
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    log.info("Running queued jobs for %s.", os.environ.get("GTM_TARGET") or "this project")
    import time
    started = time.monotonic()
    for _ in range(MAX_JOBS):
        if time.monotonic() - started > RUN_MINUTES * 60:   # leave room before the workflow's limit
            log.info("Time is up for this run; the next run picks up what is left.")
            return
        claimed = call("next_job")
        job = claimed.get("job")
        if not job:
            log.info("No more queued jobs.")
            return
        if not apply_budget(job, claimed.get("budget"), call):
            continue
        process(job, call)


if __name__ == "__main__":
    main()
