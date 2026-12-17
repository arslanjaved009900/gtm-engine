"""Sending-domain checks for our own sender: is each domain set up to send cold email safely?

Before a mailbox sends, its domain must publish:
  SPF    a TXT record "v=spf1 ..." on the domain itself (exactly one, or receivers ignore both);
  DMARC  a TXT record "v=DMARC1 ..." on _dmarc.<domain>;
  DKIM   a key on <selector>._domainkey.<domain>. The selector is the provider's choice and cannot be read
         from DNS, so the common ones are tried (Google "google", Microsoft "selector1"/"selector2", and a few
         generic ones). A missing DKIM key is a warning, not a stop: the provider may use a selector we
         don't know.

A domain with no SPF or no DMARC does not send (`ok` False): mail from it lands in spam and burns the
domain's reputation. Results are kept in native/domains.json and checked again every RECHECK_HOURS. A DNS
lookup that fails (the resolver is down, a timeout) is "unknown", never a failure: the last answer is kept,
and with none yet the domain may send, so a resolver hiccup cannot stop every campaign.

The resolver is pluggable: `txt(name) -> list[str] | None` (None: no such record; raises LookupFailed on a
DNS error). The default uses dnspython.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

log = logging.getLogger(__name__)
RECHECK_HOURS = 12
DKIM_SELECTORS = ("google", "selector1", "selector2", "default", "dkim", "k1", "s1", "s2", "mail")
FILE = "domains.json"


class LookupFailed(Exception):
    """The DNS lookup itself failed (not 'no such record')."""


Txt = Callable[[str], "list[str] | None"]


@dataclass
class DomainCheck:
    domain: str
    checked_at: str
    spf: bool | None = None          # None: the lookup failed
    dmarc: bool | None = None
    dkim: bool | None = None
    dkim_selector: str = ""
    problems: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """May send: SPF and DMARC are not known to be missing."""
        return self.spf is not False and self.dmarc is not False

    def as_dict(self) -> dict:
        return {**asdict(self), "ok": self.ok}


def dnspython_txt(name: str) -> list[str] | None:
    import dns.exception
    import dns.resolver
    try:
        answer = dns.resolver.resolve(name, "TXT", lifetime=8)
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
        return None
    except dns.exception.DNSException as exc:
        raise LookupFailed(str(exc)) from exc
    return [b"".join(r.strings).decode("utf-8", "replace") for r in answer]


def check_domain(domain: str, txt: Txt = dnspython_txt, at: datetime | None = None) -> DomainCheck:
    domain = domain.strip().lower().rstrip(".")
    c = DomainCheck(domain=domain, checked_at=(at or datetime.now(UTC)).isoformat(timespec="seconds"))
    # SPF
    try:
        spf = [r for r in (txt(domain) or []) if r.lower().startswith("v=spf1")]
        if not spf:
            c.spf = False
            c.problems.append(f"{domain} has no SPF record (a TXT record starting v=spf1)")
        elif len(spf) > 1:
            c.spf = False
            c.problems.append(f"{domain} has {len(spf)} SPF records; there must be exactly one")
        else:
            c.spf = True
            if spf[0].rstrip().endswith("+all"):
                c.warnings.append(f"{domain}'s SPF record ends in +all, which lets anyone send as it")
    except LookupFailed as exc:
        c.warnings.append(f"couldn't read {domain}'s SPF record: {exc}")
    # DMARC
    try:
        dmarc = [r for r in (txt(f"_dmarc.{domain}") or []) if r.lower().replace(" ", "").startswith("v=dmarc1")]
        c.dmarc = bool(dmarc)
        if not dmarc:
            c.problems.append(f"{domain} has no DMARC record (a TXT record on _dmarc.{domain} starting v=DMARC1)")
    except LookupFailed as exc:
        c.warnings.append(f"couldn't read {domain}'s DMARC record: {exc}")
    # DKIM: any common selector with a key
    failed = False
    for sel in DKIM_SELECTORS:
        try:
            rows = txt(f"{sel}._domainkey.{domain}") or []
        except LookupFailed:
            failed = True
            continue
        if any("p=" in r.replace(" ", "") for r in rows):
            c.dkim, c.dkim_selector = True, sel
            break
    else:
        c.dkim = None if failed else False
        if not failed:
            c.warnings.append(f"no DKIM key found for {domain} under the usual selectors; check the provider set it up")
    return c


class DomainChecks:
    """The checks for one client's sending domains, kept in <native dir>/domains.json."""

    def __init__(self, state_dir: Path, txt: Txt = dnspython_txt, clock: Callable[[], datetime] = lambda: datetime.now(UTC),
                 recheck_hours: float = RECHECK_HOURS):
        self.path = Path(state_dir) / FILE
        self.txt, self.clock, self.recheck = txt, clock, timedelta(hours=recheck_hours)

    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}

    def _save(self, data: dict) -> None:
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(data, indent=1))
        tmp.replace(self.path)

    def refresh(self, domains: set[str]) -> dict[str, dict]:
        """Check every domain that is new or older than RECHECK_HOURS. A lookup that fails keeps the earlier
        answer for that record."""
        data, now, changed = self._load(), self.clock(), False
        for d in sorted({x.lower() for x in domains if x}):
            old = data.get(d)
            if old and now - datetime.fromisoformat(old["checked_at"]) < self.recheck:
                continue
            new = check_domain(d, self.txt, now).as_dict()
            if old:
                for k in ("spf", "dmarc", "dkim"):
                    if new[k] is None and old.get(k) is not None:
                        new[k] = old[k]
                new["ok"] = new["spf"] is not False and new["dmarc"] is not False
            data[d] = new
            changed = True
            if not new["ok"]:
                log.warning("Sending domain %s is not set up: %s", d, "; ".join(new["problems"]))
        if changed:
            self._save(data)
        return data

    def blocked(self, domains: set[str]) -> dict[str, list[str]]:
        """Domains that must not send now, with the reasons."""
        data = self.refresh(domains)
        return {d: v.get("problems") or ["not set up"] for d, v in data.items()
                if d in {x.lower() for x in domains} and not v.get("ok", True)}
