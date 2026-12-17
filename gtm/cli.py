"""`gtm` command line: runs the agents, the approval gates and the launch steps."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from gtm.config import Settings
from gtm.store import ClientStore, GateError, slugify

TEMPLATES = Path(__file__).resolve().parent / "templates"
DOCS = ("brain", "general_icp", "campaign_icp", "sequence")


def _store(settings: Settings, client: str) -> ClientStore:
    return ClientStore(settings.data_dir, client)


def _treg_budget(settings: Settings):
    from gtm.providers.treg import TregBudget
    return TregBudget(settings.treg_ledger, settings.treg_max_cost_per_1000, settings.treg_max_per_lead)


def _optional_secret(name: str, client: str) -> str | None:
    from gtm.config import secret
    try:
        return secret(name, client)
    except ValueError:
        return None


def _providers(client: str, settings: Settings):
    from gtm.providers.factory import build_providers
    return build_providers(client, settings, strict=True).providers


def _pipeline(store: ClientStore, settings: Settings, *, llm: bool = True, providers: bool = False):
    from gtm.events import default_event_log
    from gtm.pipeline import Pipeline
    model = None
    if llm:
        from gtm.llm_fallback import make_llm  # imported lazily so offline commands need no credentials
        model = make_llm(settings, store.client)
    return Pipeline(store, model, settings, providers=_providers(store.client, settings) if providers else None,
                    events=default_event_log(settings.data_dir))


def cmd_init(args, settings: Settings) -> None:
    store = _store(settings, args.client)
    if store.exists():
        sys.exit(f"{store.dir} already exists.")
    (store.dir / "inputs").mkdir(parents=True)
    text = (TEMPLATES / "intake.yaml").read_text()
    if args.name:
        text = text.replace('  name: ""                      # 1.', f'  name: {json.dumps(args.name)}  # 1.', 1)
    if args.website:
        text = text.replace('  website: ""', f'  website: {json.dumps(args.website)}', 1)
    (store.dir / "intake.yaml").write_text(text)
    print(f"Created {store.dir}/intake.yaml. Fill it in, drop transcripts or case studies "
          f"(.md/.txt) into {store.dir}/inputs/, then run: gtm intake {args.client}")


def cmd_new_campaign(args, settings: Settings) -> None:
    store = _store(settings, args.client)
    campaign = slugify(args.name)
    folder = store.dir / "campaigns" / campaign
    if (folder / "brief.yaml").exists():
        sys.exit(f"{folder}/brief.yaml already exists.")
    folder.mkdir(parents=True)
    text = (TEMPLATES / "brief.yaml").read_text().replace('name: ""', f"name: {json.dumps(args.name)}", 1)
    (folder / "brief.yaml").write_text(text)
    print(f"Created {folder}/brief.yaml. Fill it in, then run: gtm campaign-icp {args.client} {campaign}")


def cmd_intake(args, settings: Settings) -> None:
    store = _store(settings, args.client)
    v = _pipeline(store, settings).intake(research=not args.no_research)
    print(f"Saved business brain v{v}. Review: gtm show {args.client} brain\n"
          f"Then approve (gate G1): gtm approve {args.client} brain --by <name>")


def cmd_general_icp(args, settings: Settings) -> None:
    store = _store(settings, args.client)
    v = _pipeline(store, settings).general_icp()
    print(f"Saved general ICP v{v}. Review: gtm show {args.client} general_icp\n"
          f"Then approve (gate G1): gtm approve {args.client} general_icp --by <name>")


def cmd_campaign_icp(args, settings: Settings) -> None:
    store = _store(settings, args.client)
    v = _pipeline(store, settings).campaign_icp(args.campaign)
    print(f"Saved campaign ICP v{v}. Review: gtm show {args.client} campaign_icp --campaign {args.campaign}\n"
          f"Then approve (gate G1): gtm approve {args.client} campaign_icp --campaign {args.campaign} --by <name>")


def cmd_write(args, settings: Settings) -> None:
    store = _store(settings, args.client)
    result = _pipeline(store, settings).write_copy(args.campaign)
    state = "passed the critic" if result.verdict.passed else "did NOT pass the critic"
    print(f"Saved sequence v{result.sequence_version} after {result.rounds} round(s); it {state}.")
    for reason in result.verdict.reasons:
        print(f"  - {reason}")
    print(f"Review: gtm show {args.client} sequence --campaign {args.campaign}\n"
          f"Then approve (gate G2): gtm approve {args.client} sequence --campaign {args.campaign} --by <name>")


def cmd_build_list(args, settings: Settings) -> None:
    store = _store(settings, args.client)
    r = _pipeline(store, settings, llm=False, providers=True).build_list(args.campaign, args.limit)
    print(f"Searched {r.searched}, added {r.added} new candidates, skipped {r.skipped_duplicates} duplicates.")
    print(f"Enriched {r.enriched}, no email for {r.no_email}, verified {r.verified}. "
          f"Credits spent this run: {r.credits_spent}; left in budget: {r.credits_left}.")
    for reason, n in sorted(r.rejected.items(), key=lambda x: -x[1]):
        print(f"  rejected {n:4}  {reason}")
    if r.waiting:
        print(f"{r.waiting} leads are waiting for an enrichment budget; the next build-list run retries them.")
    for note in r.notes:
        print(f"  note: {note}")
    if "treg" in settings.enrichers and settings.treg_ledger.exists():
        print(_treg_budget(settings).summary())
    if r.exhausted:
        print("The search has no more results; widen the campaign ICP filters for more leads.")
    print(f"Next: gtm qualify {args.client} {args.campaign}")


def cmd_qualify(args, settings: Settings) -> None:
    store = _store(settings, args.client)
    r = _pipeline(store, settings).qualify(args.campaign)
    print(f"Assessed {r.assessed}: {r.qualified} qualified, {r.rejected} rejected.\n"
          f"Review: gtm leads {args.client} {args.campaign}\n"
          f"Next (needs the sequence approved, gate G2): gtm research {args.client} {args.campaign}")


def cmd_research(args, settings: Settings) -> None:
    store = _store(settings, args.client)
    r = _pipeline(store, settings).research(args.campaign, max_accounts=args.max_accounts)
    print(f"Researched {r.accounts} accounts for {r.leads} leads: {r.with_research} with a sourced "
          f"observation, {r.fallbacks} using a fallback.")
    for problem in r.problems[:20]:
        print(f"  replaced unsafe value: {problem}")
    print(f"Review: gtm leads {args.client} {args.campaign} --out leads.csv\n"
          f"Next: gtm launch {args.client} {args.campaign}")


def cmd_launch(args, settings: Settings) -> None:
    store = _store(settings, args.client)
    r = _pipeline(store, settings, llm=False, providers=True).launch(args.campaign, activate=args.activate)
    print(f"Instantly campaign {r.campaign_id} ({'created' if r.created else 'existing'}); "
          f"uploaded {r.uploaded} leads; daily limit {r.decision.daily_limit}/inbox from "
          f"{', '.join(r.decision.senders)}.")
    for reason in r.decision.reasons:
        print(f"  guardian: {reason}")
    for problem in r.problems:
        print(f"  not uploaded: {problem}")
    if r.activated:
        print("Campaign is ACTIVE. Schedule the guardian: gtm guard "
              f"{args.client} {args.campaign} (hourly).")
    else:
        print(f"Campaign is paused. Review it in Instantly, then: gtm launch {args.client} {args.campaign} --activate")


def cmd_guard(args, settings: Settings) -> None:
    store = _store(settings, args.client)
    d = _pipeline(store, settings, llm=False, providers=True).guard(args.campaign, apply=not args.dry_run)
    print(f"Guardian: {d.action.upper()} (daily limit {d.daily_limit}/inbox)")
    for reason in d.reasons:
        print(f"  {reason}")


def cmd_guardian_reset(args, settings: Settings) -> None:
    from gtm.guardian import GuardianState
    store = _store(settings, args.client)
    if args.limit > settings.caps.max_daily_per_inbox:
        sys.exit(f"--limit may not exceed the hard cap of {settings.caps.max_daily_per_inbox}.")
    GuardianState(store.dir / "campaigns" / args.campaign).reset(args.limit, by=args.by)
    from gtm.operator import LaunchRecord
    record = LaunchRecord(store.dir / "campaigns" / args.campaign)
    rec = record.load()
    if rec.get("max_total") is not None:            # lift the slow-down's cap on the daily volume too
        rec.pop("max_total")
        record.save({**rec, "daily_limit": args.limit})
    print(f"Guardian ceiling for {args.campaign} reset to {args.limit}/inbox by {args.by}. "
          "Instantly keeps its current limit until the next launch run.")


def cmd_leads(args, settings: Settings) -> None:
    import csv
    from gtm.leads import LeadStore
    store = _store(settings, args.client)
    ls = LeadStore(store.dir / "campaigns" / args.campaign)
    leads = ls.load()
    if not leads:
        sys.exit(f"No leads yet. Run: gtm build-list {args.client} {args.campaign}")
    for status, n in sorted(ls.counts().items()):
        print(f"{status:12} {n}")
    print(f"credits spent: {ls.state().get('credits_spent', 0)}")
    if args.out:
        fields = ["status", "fit_score", "first_name", "last_name", "title", "company_name", "company_domain",
                  "email", "verification", "reject_reason", "variables", "variable_sources", "fit_reasons"]
        with open(args.out, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            for lead in leads:
                row = lead.model_dump(include=set(fields))
                row.update(variables=json.dumps(lead.variables), variable_sources=json.dumps(lead.variable_sources),
                           fit_reasons=" | ".join(lead.fit_reasons))
                w.writerow(row)
        print(f"Wrote {args.out}")


def cmd_doctor(args, settings: Settings) -> None:
    """Read-only checks that the vendor keys and REST paths work. Spends no credits."""
    from gtm.config import secret
    from gtm.providers import apollo, instantly
    from gtm.providers.base import ProviderError
    ok = True

    def check(label: str, fn) -> None:
        nonlocal ok
        try:
            print(f"OK    {label}: {fn()}")
        except (ProviderError, ValueError) as e:
            ok = False
            print(f"FAIL  {label}: {e}")

    def apollo_search():
        a = apollo.Apollo(secret("APOLLO_API_KEY", args.client))
        data = a.api.request("POST", apollo.ENDPOINTS["search"],
                             json={"person_titles": ["chief executive officer"], "page": 1, "per_page": 1})
        return f"keys {sorted(data)[:8]}"

    def instantly_accounts():
        i = instantly.Instantly(secret("INSTANTLY_API_KEY", args.client))
        accts = i.list_accounts()
        return f"{len(accts)} inboxes; " + ", ".join(
            f"{a.email} (warmup {a.warmup_score}, {'active' if a.active else 'inactive'})" for a in accts[:5])

    def instantly_campaigns():
        i = instantly.Instantly(secret("INSTANTLY_API_KEY", args.client))
        data = i.api.request("GET", instantly.ENDPOINTS["campaigns"], params={"limit": 1})
        return f"keys {sorted(data)[:8]}"

    def treg_free_probe():
        # Max cost of $0.000001 fits no provider, so a working token gets 402 route_max_cost:
        # it proves the token and the path, and Treg charges nothing.
        from gtm.providers import treg
        c = treg.TregClient(secret("TREG_API_KEY", args.client), retries=0)
        a = c.call(treg.EMAIL_FIND, {"first_name": "Test", "last_name": "Probe", "domain": "example.com"},
                   max_cost_micro=1)
        if a.status == 402 and treg._error(a) == "route_max_cost":
            return f"token accepted, no charge. {_treg_budget(settings).summary()}"
        if a.status in (401, 403):
            raise ProviderError(f"token refused ({a.status})")
        if a.status == 402:
            raise ProviderError(f"payment required: {treg._error(a)} (top up the Treg balance)")
        if a.status < 300:
            return f"answered {a.status}, cost {a.cost_micro} micro-USD (expected a free refusal)"
        raise ProviderError(f"{a.status}: {str(a.body)[:200]}")

    check(f"Apollo search {apollo.ENDPOINTS['search']}", apollo_search)
    check(f"Instantly accounts {instantly.ENDPOINTS['accounts']}", instantly_accounts)
    check(f"Instantly campaigns {instantly.ENDPOINTS['campaigns']}", instantly_campaigns)
    if "treg" in settings.enrichers:
        if _optional_secret("TREG_API_KEY", args.client):
            check("Treg email finder (free probe)", treg_free_probe)
        else:
            print("SKIP  Treg: TREG_API_KEY not set, so the waterfall runs without it.")
    if not ok:
        sys.exit("Fix the failures above (keys, or a path in gtm/providers/*.py ENDPOINTS) before building lists.")


KEY_SERVICES = ("ANTHROPIC_API_KEY", "APOLLO_API_KEY", "INSTANTLY_API_KEY", "TREG_API_KEY", "SMARTLEAD_API_KEY",
                "INBOXKIT_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY")


def _model_fits(model: str, provider: str) -> bool:
    """A fallback model name only means something to its own provider (deepseek-* vs. the rest)."""
    return model.lower().startswith("deepseek") == (provider == "deepseek")


def _check_key(name: str, value: str) -> str:
    """One cheap, read-only call that proves a key works. Spends no credits."""
    from gtm.providers.base import ProviderError
    if name.startswith("ANTHROPIC_API_KEY"):
        import anthropic
        try:
            anthropic.Anthropic(api_key=value).models.list(limit=1)
        except anthropic.AuthenticationError:
            raise ProviderError("key refused by Anthropic")
        except anthropic.APIError as e:
            raise ProviderError(f"Anthropic error: {e}")
        return "accepted by Anthropic"
    if name.startswith(("OPENAI_API_KEY", "DEEPSEEK_API_KEY")):     # the AI fallback: list models, free
        from gtm.llm_fallback import PROVIDERS, FallbackUnavailable, OpenAICompatLLM
        provider = PROVIDERS["openai" if name.startswith("OPENAI") else "deepseek"]
        import os
        client = name[len(provider.key_name) + 1:].lower().replace("_", "-") or None
        model = (os.environ.get(f"GTM_LLM_FALLBACK_MODEL_{name[len(provider.key_name) + 1:]}" if client else "")
                 or os.environ.get("GTM_LLM_FALLBACK_MODEL") or None)
        if model and not _model_fits(model, provider.name):
            model = None
        try:
            return OpenAICompatLLM(provider, value, model, Settings()).check()
        except FallbackUnavailable as e:
            raise ProviderError(str(e))
    if name.startswith("APOLLO_API_KEY"):
        from gtm.providers import apollo
        data = apollo.Apollo(value).api.request(
            "POST", apollo.ENDPOINTS["search"], json={"person_titles": ["ceo"], "page": 1, "per_page": 1})
        return "search works" if isinstance(data, dict) else "answered"
    if name.startswith("INSTANTLY_API_KEY"):
        from gtm.providers import instantly
        accts = instantly.Instantly(value).list_accounts()
        active = sum(a.active for a in accts)
        return f"{len(accts)} sending inboxes ({active} active)"
    if name.startswith("SMARTLEAD_API_KEY"):
        from gtm.providers.smartlead import Smartlead
        return Smartlead(value).check()
    if name.startswith("INBOXKIT_API_KEY"):
        from gtm.inboxkit import InboxKit
        data = InboxKit(value, "").api.request("GET", "/v1/api/account")
        return "key accepted" + (f" (team {data['team']})" if isinstance(data, dict) and data.get("team") else "")
    if name.startswith("TREG_API_KEY"):
        from gtm.providers import treg
        a = treg.TregClient(value, retries=0).call(
            treg.EMAIL_FIND, {"first_name": "Test", "last_name": "Probe", "domain": "example.com"}, max_cost_micro=1)
        if a.status == 402 and treg._error(a) == "route_max_cost":
            return "key accepted (free check, nothing charged)"
        if a.status in (401, 403):
            raise ProviderError("key refused by Treg")
        if a.status == 402:
            raise ProviderError(f"Treg balance problem: {treg._error(a)}")
        if a.status < 300:
            return "key accepted"
        raise ProviderError(f"Treg answered {a.status}")
    raise ProviderError("unknown service")


def cmd_check_keys(args, settings: Settings) -> None:
    """Test every API key in the environment (one free read call each)."""
    import os
    from gtm.providers.base import ProviderError
    names = sorted(n for n in os.environ if n.startswith(KEY_SERVICES) and os.environ[n])
    checks = []
    for name in names:
        try:
            detail, ok = _check_key(name, os.environ[name]), True
        except (ProviderError, ValueError) as e:
            detail, ok = str(e)[:280], False
        except Exception as e:  # network trouble etc.: report it, keep checking the rest
            detail, ok = f"{type(e).__name__}: {str(e)[:250]}", False
        checks.append({"name": name, "ok": ok, "detail": detail})
        print(f"{'OK  ' if ok else 'FAIL'}  {name}: {detail}")
    missing = [s for s in KEY_SERVICES[:3] if not any(n.startswith(s) for n in names)]
    for s in missing:
        checks.append({"name": s, "ok": False, "detail": "not saved yet"})
        print(f"MISSING  {s}")
    if args.report:
        from gtm.worker_env import call
        call("report", checks=checks)
        print("Results sent to the GTM Engine page.")
    if not all(c["ok"] for c in checks):
        sys.exit(1)


def cmd_senders_check(args, settings: Settings) -> None:
    """Which sending engine a client uses and whether it works (keys, mailbox sign-ins); prints no secret."""
    from gtm import senders
    rows = senders.check(args.client, settings)
    for r in rows:
        print(f"{'OK  ' if r['ok'] else 'FAIL'}  {r['name']}: {r['detail']}")
    if not all(r["ok"] for r in rows):
        sys.exit(1)


def cmd_treg(args, settings: Settings) -> None:
    """Treg spend against the cost-per-1,000 rule, overall and by client."""
    budget = _treg_budget(settings)
    print(budget.summary())
    for client, c in sorted(budget.load()["by_client"].items()):
        avg = c["spent_micro"] / c["leads"] / 1000 if c["leads"] else 0.0
        print(f"  {client:20} {c['leads']:6} leads  ${c['spent_micro'] / 1e6:8.2f}  (${avg:.2f} per 1,000)")


def _autopilot(args, settings: Settings):
    from gtm.autopilot import Autopilot, load_settings
    from gtm.events import default_event_log
    from gtm.llm_fallback import make_llm
    from gtm.pipeline import Pipeline
    from gtm.providers.factory import build_providers
    store = _store(settings, args.client)
    built = build_providers(store.client, settings)
    pipe = Pipeline(store, make_llm(settings, store.client), settings, providers=built.providers,
                    events=default_event_log(settings.data_dir))
    return Autopilot(pipe, load_settings(store), built.missing)


def cmd_pipeline(args, settings: Settings) -> None:
    """Deals by stage and the next actions that are due."""
    from gtm.crm import Pipeline as Deals
    deals = Deals(settings.data_dir / args.client)
    summary = deals.summary()
    print(f"{summary['deals']} deals; meetings booked in 7 days: {summary['meetings_booked_7d']}, "
          f"held: {summary['meetings_held_7d']}")
    for stage, n in summary["by_stage"].items():
        if n:
            print(f"  {stage:15} {n}")
    for d in sorted(deals.due(), key=lambda d: d["next_action_at"]):
        print(f"  due {d['next_action_at']}  {d['email']:35} {d['next_action']} ({d['owner']})")


def cmd_report(args, settings: Settings) -> None:
    """Results for the last N days, measured in meetings: reports/results-<date>.md and .json."""
    from gtm.report import write
    path = write(settings.data_dir / args.client, days=args.days, tz=args.tz)
    print(path.read_text())
    print(f"Saved to {path}")


def cmd_calendar_connect(args, settings: Settings) -> None:
    """Sign in to the host's calendar once, on your own computer, and print the refresh token to save
    on the admin keys page. Nothing is written to disk."""
    import getpass
    import http.server
    import secrets as _secrets
    import webbrowser
    from urllib.parse import parse_qs, urlparse

    from gtm.booking import connect_url, exchange_code
    client_id = args.client_id or input("OAuth client ID: ").strip()
    client_secret = getpass.getpass("OAuth client secret (hidden): ").strip()
    host = "127.0.0.1" if args.provider == "google" else "localhost"
    redirect = f"http://{host}:{args.port}"
    state = _secrets.token_urlsafe(16)
    got: dict = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - http.server API
            q = parse_qs(urlparse(self.path).query)
            if "code" not in q and "error" not in q:
                self.send_response(404)
                self.end_headers()
                return
            got.update({k: v[0] for k, v in q.items()})
            ok = got.get("state") == state and "code" in got
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(("Signed in. You can close this tab and go back to the terminal." if ok
                              else "Sign-in did not complete. Go back to the terminal.").encode())

        def log_message(self, *a):
            pass

    url = connect_url(args.provider, client_id, redirect, state, tenant=args.tenant)
    print(f"Open this page and sign in with the calendar the meetings go on:\n\n{url}\n")
    webbrowser.open(url)
    with http.server.HTTPServer(("127.0.0.1", args.port), Handler) as server:
        while not got:
            server.handle_request()
    if got.get("state") != state:
        raise SystemExit("The sign-in answer did not match this request; run the command again.")
    if "error" in got:
        raise SystemExit(f"Sign-in refused: {got.get('error')}: {got.get('error_description', '')}")
    token = exchange_code(args.provider, client_id, client_secret, got["code"], redirect, tenant=args.tenant)
    prefix = "GOOGLE_CALENDAR" if args.provider == "google" else "MS_CALENDAR"
    suffix = f"_{args.client.upper().replace('-', '_')}" if args.client else ""
    print("Save these on the admin keys page (app.layveo.com/admin/keys):\n")
    print(f"  {prefix}_CLIENT_ID{suffix}      = {client_id}")
    print(f"  {prefix}_CLIENT_SECRET{suffix}  = (the secret you just typed)")
    print(f"  {prefix}_REFRESH_TOKEN{suffix}  = {token}")
    if args.provider == "microsoft" and args.tenant != "common":
        print(f"  MS_CALENDAR_TENANT{suffix}     = {args.tenant}")


def cmd_calendar_check(args, settings: Settings) -> None:
    """Read the client's calendar with the saved keys and show the times the agent would offer."""
    from datetime import datetime, timedelta, timezone

    from gtm.autopilot import load_settings
    from gtm.booking import calendar_from_env, find_slots
    store = ClientStore(settings.data_dir, args.client)
    rules = load_settings(store).booking
    cal = calendar_from_env(rules, args.client)
    if cal is None:
        raise SystemExit(f"No {rules.calendar} calendar keys for {args.client}: run `gtm calendar-connect`.")
    now_at = datetime.now(timezone.utc)
    busy = cal.busy(now_at, now_at + timedelta(days=rules.days_ahead + 1))
    print(f"Booking is {'ON' if rules.enabled else 'OFF'} for {args.client} ({rules.calendar}, "
          f"{rules.host_timezone}, {rules.working_hours}). {len(busy)} busy blocks in the next "
          f"{rules.days_ahead} days.")
    minutes = rules.meeting_minutes or 30
    for s in find_slots(busy, rules, now_at=now_at, minutes=minutes, lead_tz=args.lead_tz, count=args.count):
        print(f"  {s.label(args.lead_tz or rules.host_timezone)}  ({s.id})")


def cmd_linkedin_check(args, settings: Settings) -> None:
    """The client's LinkedIn accounts and their status in Unipile (names and statuses only)."""
    from gtm.linkedin import AccountBook, accounts
    from gtm.providers.unipile import Unipile, UnipileError
    store = _store(settings, args.client)
    accts = accounts(store.dir)
    if not accts:
        sys.exit("No LinkedIn account connected for this client yet: connect one on the LinkedIn page.")
    client = Unipile.from_env(args.client)
    if client is None:
        sys.exit("Set UNIPILE_API_KEY on the admin keys page first.")
    engine = AccountBook(store.dir).data
    for a in accts:
        try:
            status = Unipile.account_status(client.account(a["account_id"]))
        except UnipileError as exc:
            status = f"error: {str(exc)[:120]}"
        local = (engine.get(a["account_id"]) or {}).get("status", "not used yet")
        print(f"{a['name']}: {status} in Unipile; engine: {local}; "
              f"{'enabled' if a['enabled'] else 'disabled'}, {a['daily_invites']} invites and "
              f"{a['daily_messages']} messages a day, {a['working_hours']} {a['timezone']}")


def cmd_meeting(args, settings: Settings) -> None:
    """A person records how a booked meeting went: held, no-show or cancelled."""
    from datetime import datetime, timezone

    from gtm.booking import MeetingBook
    from gtm.crm import Pipeline as Deals
    from gtm.followups import FollowUps
    client_dir = settings.data_dir / args.client
    book, deals = MeetingBook(client_dir), Deals(client_dir)
    m = next((m for m in reversed(book.meetings) if m["email"] == args.email.lower()), None)
    if m is None:
        raise SystemExit(f"No meeting booked with {args.email}.")
    m.update(status=args.outcome, outcome_by=args.by, outcome_at=datetime.now(timezone.utc).isoformat(),
             **({"cancelled_by": "person", "cancelled_at": datetime.now(timezone.utc).isoformat()}
                if args.outcome == "cancelled" else {}))
    book.save()
    if args.outcome == "held":
        deals.move(args.email, "meeting_held", f"held, recorded by {args.by}")
        deals.set_next(args.email, "qualify the deal and plan the next step", None, owner="you")
    elif args.outcome == "no-show":
        deals.move(args.email, "interested", f"no-show, recorded by {args.by}", force=True)
        FollowUps(client_dir).schedule(email=args.email, campaign=m.get("campaign", ""), days=0, kind="no_show",
                                       reason=f"missed the meeting on {m['start']}")
    else:
        deals.move(args.email, "interested", f"cancelled, recorded by {args.by}", force=True)
    print(f"{args.email}: {args.outcome}")


def cmd_server_worker(args, settings: Settings) -> None:
    """The Layveo server's always-on worker (gtm/server_worker.py)."""
    from gtm.server_worker import main as worker_main
    worker_main(interval=args.interval, state=args.state)


def cmd_send_worker(args, settings: Settings) -> None:
    """Our own sender: read replies and bounces, then send what is due, every --interval seconds."""
    import time as _time

    from gtm.providers.factory import native_sender
    sender = native_sender(args.client, settings)
    if sender is None:
        raise SystemExit(f"Set MAILBOXES_{args.client.upper().replace('-', '_')} (a JSON list of mailboxes).")
    while True:
        counts = sender.tick()
        logging.getLogger("gtm.send_worker").info("send-worker %s: %s", args.client, counts)
        if args.once:
            print(counts)
            return
        _time.sleep(args.interval)


def cmd_placement_test(args, settings: Settings) -> None:
    """Inbox placement test for our own sender: send a test from each mailbox to the seed inboxes, then
    (a few minutes later, or with --wait) check where each one landed. Mailboxes in spam rest 72 hours."""
    import time as _time

    from gtm import placement
    from gtm.providers.factory import native_sender
    sender = native_sender(args.client, settings)
    if sender is None:
        raise SystemExit(f"Set MAILBOXES_{args.client.upper().replace('-', '_')} (a JSON list of mailboxes).")
    seeds = placement.load_seeds(args.client)
    if not seeds:
        raise SystemExit("Set SEED_MAILBOXES (a JSON list of seed inboxes, the same shape as MAILBOXES).")
    did, details = placement.step(sender, seeds, force_send=args.send)
    if did == "sent" and args.wait:
        print(f"Sent tests from {len(details['tests'])} mailboxes; checking in {args.wait} minutes.")
        _time.sleep(args.wait * 60)
        did, details = "checked", placement.check_tests(sender, seeds)
    if did == "sent":
        print(f"Sent tests from {len(details['tests'])} mailboxes to {len(seeds)} seeds. Run this again in "
              f"{placement.CHECK_AFTER_MINUTES} minutes to see where they landed.")
    elif did == "waiting":
        print(f"Tests were sent less than {placement.CHECK_AFTER_MINUTES} minutes ago; run this again shortly.")
    elif did == "checked":
        for mailbox, result in sorted(details.items()):
            print(f"  {mailbox:40} {result}")
        left = placement.pending(sender).get("tests") or {}
        if left:
            print(f"{len(left)} tests have not arrived yet; run this again later.")
    else:
        print("A test ran in the last 7 days; use --send to run one now.")
        for mailbox, r in sorted(placement.results(sender).items()):
            print(f"  {mailbox:40} {r.get('result', '')} ({r.get('tested_at', '')})")


def cmd_plan(args, settings: Settings) -> None:
    ap = _autopilot(args, settings)
    ap.cfg = ap.cfg.model_copy(update={"enabled": True, "max_active_campaigns": len(ap.active()) + args.count})
    ap.plan()
    ap._save()
    print(ap.report.note())


def cmd_autopilot(args, settings: Settings) -> None:
    ap = _autopilot(args, settings)
    if args.once:
        ap.cfg = ap.cfg.model_copy(update={"enabled": True})
    print(ap.run().note())


def cmd_approve(args, settings: Settings) -> None:
    store = _store(settings, args.client)
    v = store.approve(args.doc, by=args.by, campaign=args.campaign)
    print(f"Approved {store.key(args.doc, args.campaign)} v{v} for {args.client} (by {args.by}).")


def cmd_show(args, settings: Settings) -> None:
    from gtm import render
    from gtm.schemas import BusinessBrain, CampaignICP, Critique, GeneralICP, Sequence

    store = _store(settings, args.client)
    if args.doc == "brain":
        md = render.brain_md(store.load("brain", BusinessBrain, version=args.version))
    elif args.doc == "general_icp":
        md = render.general_icp_md(store.load("general_icp", GeneralICP, version=args.version))
    elif args.doc == "campaign_icp":
        md = render.campaign_icp_md(store.load("campaign_icp", CampaignICP, args.campaign, args.version))
    else:
        seq = store.load("sequence", Sequence, args.campaign, args.version)
        try:
            crit = store.load("critique", Critique, args.campaign, args.version)
        except FileNotFoundError:
            crit = None
        md = render.sequence_md(seq, crit)
    if args.out:
        Path(args.out).write_text(md)
        print(f"Wrote {args.out}")
    else:
        print(md)


def cmd_status(args, settings: Settings) -> None:
    store = _store(settings, args.client)
    status = store.status()
    if not status:
        print(f"No documents yet for {args.client}.")
    for key, s in sorted(status.items()):
        mark = f"approved by {s['approved_by']}" if s["approved"] else "draft, needs review"
        print(f"{key:40} v{s['version']:<3} {mark}  ({s['updated_at']})")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="gtm", description="Outbound GTM agents: strategy, copy, lists and launch.")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("init", help="Create a client folder with the intake form.")
    s.add_argument("client"); s.add_argument("--name"); s.add_argument("--website")
    s.set_defaults(func=cmd_init)

    s = sub.add_parser("intake", help="Intake Analyst: build the business brain.")
    s.add_argument("client"); s.add_argument("--no-research", action="store_true",
                                             help="Skip website research (no web tools).")
    s.set_defaults(func=cmd_intake)

    s = sub.add_parser("general-icp", help="ICP Strategist: client-wide ICP.")
    s.add_argument("client"); s.set_defaults(func=cmd_general_icp)

    s = sub.add_parser("new-campaign", help="Create a campaign brief to fill in.")
    s.add_argument("client"); s.add_argument("name"); s.set_defaults(func=cmd_new_campaign)

    s = sub.add_parser("campaign-icp", help="ICP Strategist: narrow ICP for one campaign.")
    s.add_argument("client"); s.add_argument("campaign"); s.set_defaults(func=cmd_campaign_icp)

    s = sub.add_parser("write", help="Copywriter + Copy Critic loop for one campaign.")
    s.add_argument("client"); s.add_argument("campaign"); s.set_defaults(func=cmd_write)

    s = sub.add_parser("doctor", help="Check vendor keys and API paths (read-only, no credits).")
    s.add_argument("client"); s.set_defaults(func=cmd_doctor)

    s = sub.add_parser("check-keys", help="Test every API key in the environment (free, read-only).")
    s.add_argument("--report", action="store_true", help="Send results to the GTM Engine page.")
    s.set_defaults(func=cmd_check_keys)

    s = sub.add_parser("senders-check", help="The client's sending engine and whether it works (no secrets shown).")
    s.add_argument("client"); s.set_defaults(func=cmd_senders_check)

    s = sub.add_parser("treg", help="Treg spend and the average cost per 1,000 leads.")
    s.set_defaults(func=cmd_treg)

    s = sub.add_parser("build-list", help="List Builder: search, suppress, enrich, verify.")
    s.add_argument("client"); s.add_argument("campaign")
    s.add_argument("--limit", type=int, default=200, help="New candidates to add this run (default 200).")
    s.set_defaults(func=cmd_build_list)

    s = sub.add_parser("qualify", help="Qualifier: score verified leads against the campaign ICP.")
    s.add_argument("client"); s.add_argument("campaign"); s.set_defaults(func=cmd_qualify)

    s = sub.add_parser("research", help="Account Researcher + Personalizer (needs gate G2).")
    s.add_argument("client"); s.add_argument("campaign")
    s.add_argument("--max-accounts", type=int, default=50)
    s.set_defaults(func=cmd_research)

    s = sub.add_parser("leads", help="Lead counts by status; --out writes a CSV for review.")
    s.add_argument("client"); s.add_argument("campaign"); s.add_argument("--out")
    s.set_defaults(func=cmd_leads)

    s = sub.add_parser("launch", help="Campaign Operator: create paused campaign, upload leads.")
    s.add_argument("client"); s.add_argument("campaign")
    s.add_argument("--activate", action="store_true", help="Start sending (after the Guardian preflight).")
    s.set_defaults(func=cmd_launch)

    s = sub.add_parser("guard", help="Deliverability Guardian: check rates; throttle or pause.")
    s.add_argument("client"); s.add_argument("campaign")
    s.add_argument("--dry-run", action="store_true", help="Decide and log, but do not change Instantly.")
    s.set_defaults(func=cmd_guard)

    s = sub.add_parser("guardian-reset", help="A person raises the Guardian's daily-limit ceiling.")
    s.add_argument("client"); s.add_argument("campaign")
    s.add_argument("--limit", type=int, required=True); s.add_argument("--by", required=True)
    s.set_defaults(func=cmd_guardian_reset)

    s = sub.add_parser("plan", help="Campaign Strategist: plan new campaigns and write their briefs.")
    s.add_argument("client")
    s.add_argument("--count", type=int, default=2)
    s.set_defaults(func=cmd_plan)
    s = sub.add_parser("autopilot", help="Run the client's autopilot once (plan, review, build, launch, replies).")
    s.add_argument("client")
    s.add_argument("--once", action="store_true", help="Run even if autopilot.json has enabled: false.")
    s.set_defaults(func=cmd_autopilot)
    s = sub.add_parser("send-worker", help="Native sender: send due emails and read replies, in a loop.")
    s.add_argument("client"); s.add_argument("--once", action="store_true")
    s.add_argument("--interval", type=int, default=60); s.set_defaults(func=cmd_send_worker)
    s = sub.add_parser("server-worker", help="Layveo server: run queued jobs, send for every Layveo-sending "
                                             "client and the hourly bounce check, every minute.")
    s.add_argument("--interval", type=int, default=60)
    s.add_argument("--state", default="", help="Folder for lock files (default /var/lib/layveo-worker).")
    s.set_defaults(func=cmd_server_worker)
    s = sub.add_parser("placement-test", help="Native sender: inbox placement test against the seed inboxes.")
    s.add_argument("client"); s.add_argument("--send", action="store_true", help="Start a new test now.")
    s.add_argument("--wait", type=int, default=0, help="Minutes to wait after sending, then check.")
    s.set_defaults(func=cmd_placement_test)
    s = sub.add_parser("pipeline", help="Deals by stage and the next actions due.")
    s.add_argument("client"); s.set_defaults(func=cmd_pipeline)
    s = sub.add_parser("report", help="Results for the last N days: meetings, replies, pipeline.")
    s.add_argument("client"); s.add_argument("--days", type=int, default=7)
    s.add_argument("--tz", default="UTC"); s.set_defaults(func=cmd_report)
    s = sub.add_parser("calendar-connect", help="Sign in to the host's calendar once and print the keys.")
    s.add_argument("provider", choices=["google", "microsoft"]); s.add_argument("--client", default="")
    s.add_argument("--client-id", default=""); s.add_argument("--tenant", default="common")
    s.add_argument("--port", type=int, default=8765); s.set_defaults(func=cmd_calendar_connect)
    s = sub.add_parser("calendar-check", help="Show the free times the agent would offer for a client.")
    s.add_argument("client"); s.add_argument("--lead-tz", default=None)
    s.add_argument("--count", type=int, default=6); s.set_defaults(func=cmd_calendar_check)
    s = sub.add_parser("linkedin-check", help="List the client's LinkedIn accounts and their Unipile status.")
    s.add_argument("client"); s.set_defaults(func=cmd_linkedin_check)
    s = sub.add_parser("meeting", help="Record how a booked meeting went.")
    s.add_argument("client"); s.add_argument("email"); s.add_argument("outcome", choices=["held", "no-show", "cancelled"])
    s.add_argument("--by", required=True); s.set_defaults(func=cmd_meeting)
    s = sub.add_parser("approve", help="Approve the latest version of a document (gates G1/G2).")
    s.add_argument("client"); s.add_argument("doc", choices=DOCS)
    s.add_argument("--campaign"); s.add_argument("--by", required=True)
    s.set_defaults(func=cmd_approve)

    s = sub.add_parser("show", help="Render a document as markdown for review.")
    s.add_argument("client"); s.add_argument("doc", choices=DOCS)
    s.add_argument("--campaign"); s.add_argument("--version", type=int); s.add_argument("--out")
    s.set_defaults(func=cmd_show)

    s = sub.add_parser("status", help="List documents and their approval state.")
    s.add_argument("client"); s.set_defaults(func=cmd_status)
    return p


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(levelname)s %(name)s: %(message)s")
    if getattr(args, "doc", None) in {"campaign_icp", "sequence"} and not args.campaign:
        sys.exit(f"--campaign is required for {args.doc}.")
    settings = Settings()
    try:
        args.func(args, settings)
    except (GateError, FileNotFoundError, ValueError) as e:
        sys.exit(str(e))
    except Exception as e:  # surface model/API/vendor failures cleanly
        from gtm.llm import LLMError
        from gtm.operator import LaunchError
        from gtm.providers.base import ProviderError
        import anthropic
        if isinstance(e, (LLMError, anthropic.APIError)):
            sys.exit(f"Model call failed: {e}")
        if isinstance(e, ProviderError):
            sys.exit(f"Vendor API call failed: {e}")
        if isinstance(e, LaunchError):
            sys.exit(f"Launch stopped: {e}")
        raise


if __name__ == "__main__":
    main()
