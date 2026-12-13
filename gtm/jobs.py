"""Run the jobs queued on the GTM Engine page (app.yurocket.com/settings/gtm-engine/clients).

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
import traceback
from pathlib import Path
from typing import Callable

from gtm.config import Settings, secret
from gtm.store import ClientStore, GateError

log = logging.getLogger(__name__)

PATH_RE = re.compile(r"^[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*$")
CLIENT_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
MAX_JOBS = 10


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


def run_step(job: dict, store: ClientStore, pipe) -> str:
    """Run one job's step. Returns a short note for the page."""
    command, campaign = job["command"], job.get("campaign")
    if command in ("campaign_icp", "write") and not campaign:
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
    raise ValueError(f"Unknown step {command!r}.")


def explain(exc: BaseException) -> str:
    if isinstance(exc, GateError):
        return "Waiting for an approval first. " + str(exc).split(" Review it")[0]
    if isinstance(exc, FileNotFoundError):
        return "Something this step needs is missing: " + str(exc)
    name = type(exc).__name__
    if "Authentication" in name or "PermissionDenied" in name:
        return "The Claude API key was refused. Check it on the GTM Engine page."
    if "RateLimit" in name:
        return "Claude is busy or the account is out of credit. Try again later."
    return f"{name}: {exc}"


def _default_pipeline(store: ClientStore, settings: Settings):
    from gtm.events import JsonlEventLog
    from gtm.llm import ClaudeLLM
    from gtm.pipeline import Pipeline
    return Pipeline(store, ClaudeLLM(settings), settings, events=JsonlEventLog(settings.data_dir))


_SHARED_CLAUDE_KEY = os.environ.get("ANTHROPIC_API_KEY", "")


def process(job: dict, call: Callable[..., dict], make_pipeline=_default_pipeline) -> bool:
    client = job["client"]
    if not CLIENT_RE.match(client):
        call("finish", job=job["id"], ok=False, log="Bad client name.")
        return False
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        before = write_files(root, client, call("pull", client=client).get("files") or [])
        settings = dataclasses.replace(Settings(), data_dir=root)
        store = ClientStore(root, client)
        ok, note, pipe = True, "", None
        try:
            # The Claude key may be saved for this client only (ANTHROPIC_API_KEY_<CLIENT>).
            os.environ["ANTHROPIC_API_KEY"] = _SHARED_CLAUDE_KEY
            os.environ["ANTHROPIC_API_KEY"] = secret("ANTHROPIC_API_KEY", client)
            pipe = make_pipeline(store, settings)
            note = run_step(job, store, pipe)
        except Exception as exc:  # noqa: BLE001 - every failure is reported on the page
            ok, note = False, explain(exc)
            log.error("Job %s failed:\n%s", job["id"], traceback.format_exc())
        files = changed_files(root, client, before)
        if files:
            call("push", client=client, files=files)
        cost = float(getattr(getattr(pipe, "llm", None), "cost_usd", 0) or 0)
        if cost > 0:
            try:
                call("spend", rows=[{"client": client, "campaign": job.get("campaign") or "", "job_id": job["id"],
                                     "source": "claude", "usd": round(cost, 6), "detail": job["command"]}])
            except SystemExit as exc:  # spend reporting must never fail the job
                log.warning("Could not record spend: %s", exc)
            note += f" Claude cost about ${cost:.2f}."
        call("finish", job=job["id"], ok=ok, log=note)
        log.info("Job %s (%s %s %s): %s", job["id"], client, job.get("campaign") or "", job["command"], note)
        return ok


def main() -> None:
    from gtm.worker_env import call
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    for _ in range(MAX_JOBS):
        job = call("next_job").get("job")
        if not job:
            log.info("No more queued jobs.")
            return
        process(job, call)


if __name__ == "__main__":
    main()
