"""What the client has connected, so the agents only plan and run what can actually go out.

The app writes `setup.json` in the client folder when the set-up changes:
    {linkedin_accounts: n, mailboxes: n, sender: "native" | "instantly" | "smartlead" | null,
     calendar: "google" | "microsoft" | null, updated_at}
The engine reads it together with the real state, which wins when they disagree: enabled LinkedIn accounts
in linkedin/accounts.json, the mailboxes list (MAILBOXES_<CLIENT>), the chosen sender (GTM_SENDER_<CLIENT>)
and the Instantly / Smartlead keys. Key values are never read into the summary, only whether one is saved.

`asks()` are the plain things a person can do in the app (Settings → Integrations); they never name keys.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

SENDERS = ("native", "instantly", "smartlead")
SENDER_NAMES = {"native": "Layveo", "instantly": "Instantly", "smartlead": "Smartlead"}
CHANNEL_CHOICES = ("email", "email+linkedin", "linkedin")


def _has(name: str, client: str) -> bool:
    from gtm.providers.factory import optional_secret
    return bool((optional_secret(name, client) or "").strip())


def _count_mailboxes(client: str) -> int:
    from gtm.providers.factory import optional_secret
    raw = optional_secret("MAILBOXES", client)
    try:
        boxes = json.loads(raw) if raw else []
    except ValueError:
        return 0
    return sum(1 for b in boxes if isinstance(b, dict) and b.get("email")) if isinstance(boxes, list) else 0


@dataclass
class Setup:
    linkedin_accounts: int = 0          # enabled LinkedIn accounts
    mailboxes: int = 0                  # the client's own mailboxes (Layveo sender)
    sender: str | None = None           # native | instantly | smartlead | None
    calendar: str | None = None         # google | microsoft | None
    email_ready: bool = False           # an email sender that can send now
    linkedin_ready: bool = False        # at least one LinkedIn account to send from
    linkedin_service: bool = True       # the platform's LinkedIn service key is saved
    notes: list[str] = field(default_factory=list)

    @property
    def sender_name(self) -> str:
        return SENDER_NAMES.get(self.sender or "", "your email platform")

    @property
    def external_sender(self) -> bool:
        """Instantly or Smartlead run the email follow-ups themselves."""
        return self.sender in ("instantly", "smartlead")

    def channels(self) -> list[str]:
        """Channels the Strategist may plan. Nothing connected yet: email, as before (the launch waits for
        an email account)."""
        if self.linkedin_ready and self.email_ready:
            return list(CHANNEL_CHOICES)
        if self.linkedin_ready:
            return ["linkedin"]
        return ["email"]

    def fit(self, chosen: str) -> str:
        """The planned channel, changed to one the client can run."""
        allowed = self.channels()
        return chosen if chosen in allowed else ("linkedin" if allowed == ["linkedin"] else "email")

    def asks(self, *, email: bool = True, linkedin: bool = True) -> list[str]:
        """What a person needs to connect for the channels asked about, in plain words."""
        out = []
        if email and not self.email_ready:
            out.append("an email account: add one (or connect Instantly or Smartlead) in Settings → Integrations")
        if linkedin and not self.linkedin_ready:
            out.append("a LinkedIn account: connect one in Settings → Integrations")
        elif linkedin and not self.linkedin_service:
            out.append("the Layveo team to finish the LinkedIn set-up")
        return out

    def describe(self) -> str:
        """For the Strategist's prompt."""
        parts = [f"{self.linkedin_accounts} LinkedIn account(s) connected" if self.linkedin_ready
                 else "no LinkedIn account connected",
                 f"email sends through {self.sender_name}" if self.email_ready else "no email account connected"]
        return "; ".join(parts)


def read_file(client_dir: Path) -> dict:
    path = Path(client_dir) / "setup.json"
    try:
        raw = json.loads(path.read_text()) if path.exists() else {}
    except ValueError:
        raw = {}
    return raw if isinstance(raw, dict) else {}


def load(client_dir: Path, client: str, *, sender_obj=None) -> Setup:
    """The client's set-up. `sender_obj` is the email sender the run already built (it counts as ready)."""
    from gtm import linkedin
    file = read_file(client_dir)
    li_accounts = sum(1 for a in linkedin.accounts(client_dir) if a["enabled"])
    boxes = _count_mailboxes(client)             # the saved list, not the app's count: only these can send
    from gtm.providers.factory import optional_secret
    chosen = (optional_secret("GTM_SENDER", client) or "").strip().lower() or str(file.get("sender") or "").lower()
    instantly, smartlead = _has("INSTANTLY_API_KEY", client), _has("SMARTLEAD_API_KEY", client)
    if chosen not in SENDERS:
        chosen = "native" if boxes else "instantly" if instantly else "smartlead" if smartlead else ""
    ready = {"native": boxes > 0, "instantly": instantly, "smartlead": smartlead}.get(chosen, False)
    calendar = file.get("calendar") if file.get("calendar") in ("google", "microsoft") else None
    return Setup(linkedin_accounts=li_accounts, mailboxes=boxes, sender=chosen or None, calendar=calendar,
                 email_ready=bool(ready or sender_obj is not None), linkedin_ready=li_accounts > 0,
                 linkedin_service=_has("UNIPILE_API_KEY", client))


def for_autopilot(ap) -> Setup:
    """The set-up as the autopilot's run sees it (its sender, when it built one, counts as connected)."""
    providers = getattr(ap.pipe, "providers", None)
    return load(ap.store.dir, ap.store.client, sender_obj=getattr(providers, "sender", None))
