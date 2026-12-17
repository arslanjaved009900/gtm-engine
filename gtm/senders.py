"""`gtm senders-check <client>`: which sending engine a client uses and whether it works, without printing a
secret. Instantly and Smartlead: one read call with the key. Our own sender ("Layveo built-in"): every mailbox
signs in to SMTP and IMAP (password or Google/Microsoft OAuth) and out again, sending nothing. Layveo Mailboxes
(InboxKit): the platform key and the client's InboxKit workspace."""

from __future__ import annotations

from typing import Callable

from gtm.config import Settings

LABELS = {"native": "Layveo built-in (own mailboxes)", "instantly": "Instantly", "smartlead": "Smartlead"}


def _row(name: str, ok: bool, detail: str) -> dict:
    return {"name": name, "ok": ok, "detail": detail[:300]}


def _safe(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {str(exc)[:250]}"


def check_mailboxes(boxes, *, smtp_check: Callable | None = None, imap_check: Callable | None = None) -> list[dict]:
    from gtm.providers.native import SmtpTransport, imap_check as _imap_check, is_auth_error
    smtp_check = smtp_check or SmtpTransport().check
    imap_check = imap_check or _imap_check
    rows = []
    for box in boxes:
        how = {"google_oauth": "Google sign-in", "microsoft_oauth": "Microsoft sign-in"}.get(box.auth, "password")
        problems = []
        for label, fn in (("SMTP", smtp_check), ("IMAP", imap_check)):
            try:
                fn(box)
            except Exception as exc:  # noqa: BLE001 - report every mailbox
                problems.append(f"{label} {'sign-in refused' if is_auth_error(exc) else 'failed'} ({_safe(exc)})")
        detail = f"{how}" + (f", {box.source}" if box.source else "") + \
            (": signs in to SMTP and IMAP" if not problems else ": " + "; ".join(problems))
        rows.append(_row(f"mailbox {box.email}", not problems, detail))
    return rows


def check(client: str, settings: Settings | None = None, *, smtp_check: Callable | None = None,
          imap_check: Callable | None = None, smartlead_factory: Callable | None = None,
          instantly_factory: Callable | None = None, inboxkit_factory: Callable | None = None) -> list[dict]:
    """One row per check: {name, ok, detail}. The first row says which engine is selected."""
    from gtm.providers.factory import SENDER_KEYS, optional_secret, sender_mode
    settings = settings or Settings()
    mode = sender_mode(client)
    rows = [_row("sending engine", True, LABELS[mode] + ("" if optional_secret("GTM_SENDER", client)
                                                         else " (the default: GTM_SENDER is not set)"))]
    instantly_key = optional_secret("INSTANTLY_API_KEY", client)
    if mode == "instantly" or instantly_key:
        role = "sends" if mode == "instantly" else "verifies emails"
        if not instantly_key:
            rows.append(_row("Instantly", False, "no API key saved"))
        else:
            try:
                from gtm.providers.instantly import Instantly
                accts = (instantly_factory or Instantly)(instantly_key).list_accounts()
                rows.append(_row("Instantly", True, f"{role}; key accepted, {len(accts)} inboxes "
                                                    f"({sum(a.active for a in accts)} active)"))
            except Exception as exc:  # noqa: BLE001
                rows.append(_row("Instantly", False, f"{role}; {_safe(exc)}"))
    if mode == "smartlead":
        key = optional_secret("SMARTLEAD_API_KEY", client)
        if not key:
            rows.append(_row("Smartlead", False, "no API key saved"))
        else:
            try:
                from gtm.providers.smartlead import Smartlead
                rows.append(_row("Smartlead", True, (smartlead_factory or Smartlead)(key).check()))
            except Exception as exc:  # noqa: BLE001
                rows.append(_row("Smartlead", False, _safe(exc)))
    raw = optional_secret("MAILBOXES", client)
    boxes = []
    if raw:
        from gtm.providers.native import mailboxes_from_json
        try:
            boxes = mailboxes_from_json(raw)
        except (ValueError, KeyError, TypeError) as exc:
            rows.append(_row("mailboxes", False, f"the mailboxes list is not valid ({type(exc).__name__})"))
    if mode == "native":
        if not raw:
            rows.append(_row("mailboxes", False, f"no mailboxes saved ({SENDER_KEYS['native']})"))
        elif boxes:
            rows.append(_row("mailboxes", True, f"{len(boxes)} saved"))
            rows += check_mailboxes(boxes, smtp_check=smtp_check, imap_check=imap_check)
    bought = [b for b in boxes if b.inboxkit_uid]
    if bought:
        from gtm import inboxkit
        key = optional_secret("INBOXKIT_API_KEY", client)
        ws = inboxkit.workspace_uid(settings.data_dir / client)
        if not key:
            rows.append(_row("Layveo Mailboxes", False, "INBOXKIT_API_KEY not set: warmup scores are not synced"))
        else:
            try:
                api = (inboxkit_factory or inboxkit.InboxKit)(key, ws)
                statuses = api.statuses([b.inboxkit_uid for b in bought]) if ws else {}
                active = sum(1 for s in statuses.values() if s == "active")
                rows.append(_row("Layveo Mailboxes", bool(ws), f"{len(bought)} bought mailboxes; " + (
                    f"{active} active at the provider" if ws else "no workspace in inboxkit.json yet")))
            except Exception as exc:  # noqa: BLE001
                rows.append(_row("Layveo Mailboxes", False, _safe(exc)))
    return rows
