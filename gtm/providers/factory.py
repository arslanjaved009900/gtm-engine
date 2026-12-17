"""Build vendor adapters from the keys that are saved. A missing key never crashes a run:
the step that needs it reports what to add, and every other step keeps going."""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from gtm.config import Settings, secret


def optional_secret(name: str, client: str) -> str | None:
    try:
        return secret(name, client)
    except ValueError:
        return None


@dataclass
class Built:
    providers: object                      # gtm.pipeline.Providers
    missing: list[str] = field(default_factory=list)


SENDER_MODES = ("instantly", "native", "smartlead")
SENDER_KEYS = {"instantly": "INSTANTLY_API_KEY", "smartlead": "SMARTLEAD_API_KEY", "native": "MAILBOXES"}


def sender_mode(client: str) -> str:
    """'instantly', 'native' (our own SMTP/IMAP sender, "Layveo") or 'smartlead', per client via
    GTM_SENDER_<CLIENT>. With no choice saved: 'native' for a client that has mailboxes and no Instantly key,
    otherwise 'instantly'. An unknown value falls back to Instantly, as before."""
    chosen = (optional_secret("GTM_SENDER", client) or "").strip().lower()
    if not chosen:
        # Nothing chosen yet: a client with only its own mailboxes sends through Layveo (the app's default);
        # anyone else keeps Instantly, as before.
        has_boxes = bool(optional_secret("MAILBOXES", client))
        chosen = "native" if has_boxes and not optional_secret("INSTANTLY_API_KEY", client) else "instantly"
    return chosen if chosen in SENDER_MODES else "instantly"


def smartlead_sender(client: str):
    """The client's Smartlead workspace, or None when SMARTLEAD_API_KEY(_<CLIENT>) is not set."""
    key = optional_secret("SMARTLEAD_API_KEY", client)
    if not key:
        return None
    from gtm.providers.smartlead import Smartlead
    return Smartlead(key)


def make_sender(client: str, settings: Settings):
    """The client's chosen sender (see sender_mode), or None when its key or mailboxes are missing."""
    mode = sender_mode(client)
    if mode == "native":
        return native_sender(client, settings)
    if mode == "smartlead":
        return smartlead_sender(client)
    key = optional_secret("INSTANTLY_API_KEY", client)
    if not key:
        return None
    from gtm.providers.instantly import Instantly
    return Instantly(key)


def native_sender(client: str, settings: Settings):
    """The client's own sender, or None when MAILBOXES is not set."""
    from gtm.providers.native import NativeSender, mailboxes_from_json
    raw = optional_secret("MAILBOXES", client)
    if not raw:
        return None
    from gtm.domain_auth import DomainChecks
    from gtm.providers.native import DOMAIN_DAILY_CAP
    state = settings.data_dir / client / "native"
    state.mkdir(parents=True, exist_ok=True)
    cap = os.environ.get("GTM_DOMAIN_DAILY_CAP", "").strip()
    return NativeSender(state, mailboxes_from_json(raw),
                        unsubscribe_url=os.environ.get("GTM_UNSUBSCRIBE_URL", ""),
                        domain_checks=DomainChecks(state),
                        domain_daily_cap=int(cap) if cap.isdigit() else DOMAIN_DAILY_CAP)


def build_providers(client: str, settings: Settings, *, strict: bool = False) -> Built:
    from gtm.pipeline import Providers
    from gtm.providers.apollo import Apollo
    from gtm.providers.instantly import Instantly

    unknown = [name for name in settings.enrichers if name not in ("apollo", "treg")]
    if unknown:
        raise ValueError(f"GTM_ENRICHERS has unknown names: {', '.join(unknown)} (known: apollo, treg).")
    missing = []
    apollo_key = optional_secret("APOLLO_API_KEY", client)
    instantly_key = optional_secret("INSTANTLY_API_KEY", client)   # one Instantly workspace per client
    treg_key = optional_secret("TREG_API_KEY", client)
    if not apollo_key and not treg_key:
        missing.append("APOLLO_API_KEY")                           # no people source at all
    if not instantly_key:
        missing.append("INSTANTLY_API_KEY")
    if strict and missing:
        secret(missing[0], client)                                 # raises the usual message
    apollo = Apollo(apollo_key) if apollo_key else None
    instantly = Instantly(instantly_key) if instantly_key else None
    available: dict[str, object] = {"apollo": apollo} if apollo else {}
    source = apollo
    if treg_key:                                                   # Treg is optional
        from gtm.providers.treg import TregBudget, TregClient, TregEnricher
        treg = TregClient(treg_key)
        budget = TregBudget(settings.treg_ledger, settings.treg_max_cost_per_1000, settings.treg_max_per_lead)
        available["treg"] = TregEnricher(treg, budget, account=client)
        # People search: Apollo when there is a key, otherwise Treg's routed people search.
        if apollo is None or settings.people_source == "treg":
            from gtm.providers.treg_search import TregPeopleSource
            source = TregPeopleSource(treg, settings.data_dir / client / "treg_cursors.json",
                                      max_cost_usd=settings.treg_search_max_cost)
    enrichers = [available[name] for name in settings.enrichers if name in available]
    companies = None
    if treg_key:
        from gtm.providers.treg_company import TregCompanyData
        companies = TregCompanyData(treg, settings.data_dir / client / "company_facts.json", jobs=settings.company_jobs)
    sender = instantly
    mode = sender_mode(client)
    if mode != "instantly":                        # our own sender or Smartlead; Instantly still verifies emails
        sender = make_sender(client, settings)
        if sender is None:
            missing.append(SENDER_KEYS[mode])
    return Built(Providers(source=source, enrichers=enrichers, verifier=instantly, sender=sender,
                           companies=companies), missing)
