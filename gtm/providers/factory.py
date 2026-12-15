"""Build vendor adapters from the keys that are saved. A missing key never crashes a run:
the step that needs it reports what to add, and every other step keeps going."""

from __future__ import annotations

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
    if not apollo_key:
        missing.append("APOLLO_API_KEY")
    if not instantly_key:
        missing.append("INSTANTLY_API_KEY")
    if strict and missing:
        secret(missing[0], client)                                 # raises the usual message
    apollo = Apollo(apollo_key) if apollo_key else None
    instantly = Instantly(instantly_key) if instantly_key else None
    available: dict[str, object] = {"apollo": apollo} if apollo else {}
    if token := optional_secret("TREG_API_KEY", client):         # Treg is optional
        from gtm.providers.treg import TregBudget, TregClient, TregEnricher
        budget = TregBudget(settings.treg_ledger, settings.treg_max_cost_per_1000, settings.treg_max_per_lead)
        available["treg"] = TregEnricher(TregClient(token), budget, account=client)
    enrichers = [available[name] for name in settings.enrichers if name in available]
    return Built(Providers(source=apollo, enrichers=enrichers, verifier=instantly, sender=instantly), missing)
