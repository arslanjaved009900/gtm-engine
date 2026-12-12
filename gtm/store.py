"""File-based store for each client's documents, with versions and approval gates.

Layout:
    data/clients/<client>/
        intake.yaml                 answers to the intake form (written by a person)
        inputs/                     transcripts, case studies, notes (.md / .txt)
        brain/v1.json ...           BusinessBrain versions
        general_icp/v1.json ...
        campaigns/<campaign>/brief.yaml
        campaigns/<campaign>/campaign_icp/v1.json ...
        campaigns/<campaign>/sequence/v1.json ...
        campaigns/<campaign>/critique/v1.json ...
        status.json                 approval state per document

Each saved document is a new version; approval applies to one exact version, so
an edit after approval needs a fresh approval.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import TypeVar

import yaml
from pydantic import BaseModel

T = TypeVar("T", bound=BaseModel)

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


class GateError(RuntimeError):
    """A downstream step was attempted before its upstream document was approved."""


def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:63]
    if not slug:
        raise ValueError(f"Cannot make a slug from {name!r}")
    return slug


class ClientStore:
    def __init__(self, root: Path, client: str):
        if not SLUG_RE.match(client):
            raise ValueError(f"Client id must be a lowercase slug, got {client!r}")
        self.client = client
        self.dir = root / client

    # ----- paths ---------------------------------------------------------------
    def doc_dir(self, doc: str, campaign: str | None = None) -> Path:
        if campaign:
            if not SLUG_RE.match(campaign):
                raise ValueError(f"Campaign id must be a lowercase slug, got {campaign!r}")
            return self.dir / "campaigns" / campaign / doc
        return self.dir / doc

    @staticmethod
    def key(doc: str, campaign: str | None = None) -> str:
        return f"{campaign}/{doc}" if campaign else doc

    # ----- raw inputs ----------------------------------------------------------
    def exists(self) -> bool:
        return (self.dir / "intake.yaml").exists()

    def read_intake(self) -> dict:
        path = self.dir / "intake.yaml"
        if not path.exists():
            raise FileNotFoundError(f"{path} not found. Run `gtm init {self.client}` first.")
        return yaml.safe_load(path.read_text()) or {}

    def read_inputs(self) -> list[tuple[str, str]]:
        folder = self.dir / "inputs"
        if not folder.exists():
            return []
        return [
            (p.name, p.read_text(errors="replace"))
            for p in sorted(folder.iterdir())
            if p.suffix.lower() in {".md", ".txt"}
        ]

    def read_brief(self, campaign: str) -> dict:
        path = self.dir / "campaigns" / campaign / "brief.yaml"
        if not path.exists():
            raise FileNotFoundError(f"{path} not found. Run `gtm new-campaign` first.")
        return yaml.safe_load(path.read_text()) or {}

    # ----- versioned documents -------------------------------------------------
    def versions(self, doc: str, campaign: str | None = None) -> list[int]:
        folder = self.doc_dir(doc, campaign)
        if not folder.exists():
            return []
        return sorted(int(p.stem[1:]) for p in folder.glob("v*.json") if p.stem[1:].isdigit())

    def save(self, doc: str, model: BaseModel, campaign: str | None = None) -> int:
        folder = self.doc_dir(doc, campaign)
        folder.mkdir(parents=True, exist_ok=True)
        version = (self.versions(doc, campaign) or [0])[-1] + 1
        (folder / f"v{version}.json").write_text(model.model_dump_json(indent=2))
        self._set_status(doc, campaign, version=version, approved=False)
        return version

    def load(self, doc: str, schema: type[T], campaign: str | None = None,
             version: int | None = None) -> T:
        versions = self.versions(doc, campaign)
        if not versions:
            raise FileNotFoundError(f"No {self.key(doc, campaign)} saved for {self.client}.")
        v = version or versions[-1]
        return schema.model_validate_json((self.doc_dir(doc, campaign) / f"v{v}.json").read_text())

    # ----- approval gates ------------------------------------------------------
    def _status_path(self) -> Path:
        return self.dir / "status.json"

    def status(self) -> dict:
        path = self._status_path()
        return json.loads(path.read_text()) if path.exists() else {}

    def _set_status(self, doc: str, campaign: str | None, *, version: int, approved: bool,
                    by: str | None = None) -> None:
        status = self.status()
        status[self.key(doc, campaign)] = {
            "version": version,
            "approved": approved,
            "approved_by": by,
            "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        self.dir.mkdir(parents=True, exist_ok=True)
        self._status_path().write_text(json.dumps(status, indent=2))

    def approve(self, doc: str, by: str, campaign: str | None = None) -> int:
        versions = self.versions(doc, campaign)
        if not versions:
            raise FileNotFoundError(f"Nothing to approve: no {self.key(doc, campaign)} yet.")
        self._set_status(doc, campaign, version=versions[-1], approved=True, by=by)
        return versions[-1]

    def is_approved(self, doc: str, campaign: str | None = None) -> bool:
        entry = self.status().get(self.key(doc, campaign))
        return bool(entry and entry["approved"] and entry["version"] == (self.versions(doc, campaign) or [0])[-1])

    def require_approved(self, doc: str, campaign: str | None = None, gate: str = "") -> None:
        if not self.is_approved(doc, campaign):
            raise GateError(
                f"{gate + ': ' if gate else ''}{self.key(doc, campaign)} for {self.client} is not approved. "
                f"Review it, then run `gtm approve {self.client} {doc}"
                f"{' --campaign ' + campaign if campaign else ''} --by <name>`."
            )
