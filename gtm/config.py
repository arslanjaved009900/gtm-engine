"""Runtime settings, overridable with environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


@dataclass(frozen=True)
class Settings:
    model: str = field(default_factory=lambda: _env("GTM_MODEL", "claude-opus-5-5"))
    max_tokens: int = field(default_factory=lambda: int(_env("GTM_MAX_TOKENS", "16000")))
    request_timeout_s: float = field(default_factory=lambda: float(_env("GTM_TIMEOUT_S", "600")))
    data_dir: Path = field(default_factory=lambda: Path(_env("GTM_DATA_DIR", "data/clients")))
    # Effort per agent. Opus 5.5 defaults to "medium"; strategy and copy are worth more.
    effort: dict[str, str] = field(
        default_factory=lambda: {
            "intake_research": "high",
            "intake": "high",
            "general_icp": "high",
            "campaign_icp": "high",
            "copywriter": "high",
            "critic": "high",
        }
    )
    max_revision_rounds: int = 2
    min_average_score: float = 4.0
