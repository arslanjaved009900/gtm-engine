"""Runtime settings, overridable with environment variables."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


@dataclass(frozen=True)
class Caps:
    """Deliverability hard caps. The Deliverability Guardian enforces these in code.

    Values can be made stricter through the environment, never looser than the
    ABSOLUTE_* ceilings below.
    """

    max_daily_per_inbox: int = 30          # cold emails per sending inbox per day
    min_warmup_score: int = 85             # Instantly warmup health, 0-100
    min_sends_for_rates: int = 50          # rates below this sample size are noise
    bounce_throttle: float = 0.02          # >= 2% bounces: halve the daily limit
    bounce_pause: float = 0.03             # >= 3% bounces: pause the campaign
    complaint_throttle: float = 0.001      # >= 0.1% spam complaints: halve
    complaint_pause: float = 0.003         # >= 0.3% spam complaints: pause
    max_catch_all_share: float = 0.10      # of a list, before launch
    max_contacts_per_company: int = 2


ABSOLUTE_MAX_DAILY_PER_INBOX = 50
ABSOLUTE_BOUNCE_PAUSE = 0.05
ABSOLUTE_COMPLAINT_PAUSE = 0.003


def _caps() -> Caps:
    c = Caps(
        max_daily_per_inbox=int(_env("GTM_MAX_DAILY_PER_INBOX", "30")),
        min_warmup_score=int(_env("GTM_MIN_WARMUP_SCORE", "85")),
    )
    if c.max_daily_per_inbox > ABSOLUTE_MAX_DAILY_PER_INBOX:
        raise ValueError(f"GTM_MAX_DAILY_PER_INBOX may not exceed {ABSOLUTE_MAX_DAILY_PER_INBOX}.")
    assert c.bounce_pause <= ABSOLUTE_BOUNCE_PAUSE and c.complaint_pause <= ABSOLUTE_COMPLAINT_PAUSE
    return c


@dataclass(frozen=True)
class Settings:
    model: str = field(default_factory=lambda: _env("GTM_MODEL", "claude-opus-5-5"))
    max_tokens: int = field(default_factory=lambda: int(_env("GTM_MAX_TOKENS", "16000")))
    request_timeout_s: float = field(default_factory=lambda: float(_env("GTM_TIMEOUT_S", "600")))
    data_dir: Path = field(default_factory=lambda: Path(_env("GTM_DATA_DIR", "data/clients")))
    # Effort per agent. Opus 5.5 defaults to "medium"; strategy and copy are worth more.
    # Per-lead agents run at volume, so they start at medium; raise them if quality lags.
    effort: dict[str, str] = field(
        default_factory=lambda: {
            "intake_research": "high",
            "intake": "high",
            "general_icp": "high",
            "campaign_icp": "high",
            "copywriter": "high",
            "critic": "high",
            "qualifier": "medium",
            "account_research": "medium",
            "personalizer": "medium",
            "strategist": "high",
            "reviewer": "high",
            "replies": "high",
            "analyst": "high",
        }
    )
    # Model per task. Volume work goes to cheaper models; a task not listed uses `model`.
    # Keys are the output schema name (structured calls) or the research task. A failed call on a
    # cheaper model is retried once on `model`. Override with GTM_MODEL_ROUTES='{"Assessments": "..."}'.
    models: dict[str, str] = field(default_factory=lambda: {
        **{"Assessments": "claude-haiku-5-5",          # lead scoring: hundreds per campaign
           "Personalization": "claude-sonnet-5-5",     # one opener per lead
           "account_research": "claude-sonnet-5-5",    # web research per company
           "Critique": "claude-sonnet-5-5",            # copy critic: checks against a rubric
           "Review": "claude-sonnet-5-5",              # autopilot reviewer; code checks still gate
           "ReplyDecisions": "claude-sonnet-5-5",      # reply sorting and drafts
           "FollowUpDraft": "claude-sonnet-5-5",       # a check-in the lead asked for
           "ChatRoute": "claude-haiku-5-5",            # which agent a team chat message is for
           "ChatAnswer": "claude-sonnet-5-5",          # an agent answering the team's question
           "PersonalEmail": "claude-sonnet-5-5",       # one email per lead: the volume work of copywriting
           "PersonalMessage": "claude-sonnet-5-5"},    # one LinkedIn message per lead
        **json.loads(_env("GTM_MODEL_ROUTES", "{}"))})
    # Effort for routed tasks (overrides the agent's effort when the task is routed).
    model_efforts: dict[str, str] = field(default_factory=lambda: {
        "Assessments": "low", "Personalization": "medium", "account_research": "low",
        "Critique": "medium", "Review": "medium", "ReplyDecisions": "medium", "FollowUpDraft": "medium",
        "ChatRoute": "low", "ChatAnswer": "low", "PersonalEmail": "medium", "PersonalMessage": "medium"})
    # Sorting tasks: a label per item, no reasoning worth paying for. They run without extended thinking and
    # with a small output limit; one that runs out is retried once on `model` with the full settings.
    lean_tasks: dict[str, int] = field(default_factory=lambda: {"Assessments": 8000, "ChatRoute": 1500})
    max_revision_rounds: int = 2
    min_average_score: float = 4.0
    caps: Caps = field(default_factory=_caps)
    qualify_batch_size: int = 20
    # Enrichment waterfall: tried in this order, each one only for the leads still without email.
    enrichers: tuple[str, ...] = field(default_factory=lambda: tuple(
        e.strip().lower() for e in _env("GTM_ENRICHERS", "apollo,treg").split(",") if e.strip()))
    # Treg spending rule: average cost per 1,000 leads found stays under this (USD), and no
    # single lookup may cost more than the per-lead ceiling, whatever has been banked.
    treg_max_cost_per_1000: float = field(default_factory=lambda: float(_env("GTM_TREG_MAX_COST_PER_1000", "10")))
    treg_max_per_lead: float = field(default_factory=lambda: float(_env("GTM_TREG_MAX_PER_LEAD", "0.25")))

    # People search: "apollo" (default when an Apollo key exists) or "treg" (routed people search).
    people_source: str = field(default_factory=lambda: _env("GTM_PEOPLE_SOURCE", "apollo").strip().lower())
    # Company facts (size, industry, funding, open jobs) from Treg before scoring; "0" turns the job lookup off.
    company_jobs: bool = field(default_factory=lambda: _env("GTM_COMPANY_JOBS", "1").strip() not in ("0", "false", "no"))
    treg_search_max_cost: float = field(default_factory=lambda: float(_env("GTM_TREG_SEARCH_MAX_COST", "0.5")))
    treg_ledger_file: Path | None = None   # default: <data_dir>/treg_ledger.json, shared by all clients

    @property
    def treg_ledger(self) -> Path:
        return self.treg_ledger_file or self.data_dir / "treg_ledger.json"


def secret(name: str, client: str | None = None) -> str:
    """Read an API key: a per-client variable (NAME_<CLIENT>) wins over the shared one."""
    if client:
        per_client = os.environ.get(f"{name}_{client.upper().replace('-', '_')}")
        if per_client:
            return per_client
    value = os.environ.get(name, "")
    if not value:
        hint = f" (or {name}_{client.upper().replace('-', '_')})" if client else ""
        raise ValueError(f"Set {name}{hint} in the environment.")
    return value
