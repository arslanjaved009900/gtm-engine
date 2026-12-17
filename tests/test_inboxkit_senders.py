import json
import random
from datetime import datetime, timedelta, timezone

import httpx2 as httpx
import pytest

from gtm import inboxkit, senders
from gtm.config import Settings
from gtm.providers.http import JsonClient
from gtm.providers.native import NativeSender, mailboxes_from_json

UTC = timezone.utc
T0 = datetime(2026, 12, 15, 15, 0, tzinfo=UTC)
BOUGHT = [{"email": "dana@trynorthwind.com", "password": "pw", "smtp_host": "s", "imap_host": "i",
           "source": "layveo", "inboxkit_uid": "mb-1"},
          {"email": "sam@trynorthwind.com", "password": "pw", "smtp_host": "s", "imap_host": "i",
           "source": "layveo", "inboxkit_uid": "mb-2", "warmup_score": 70},
          {"email": "own@getnorthwind.com", "password": "pw", "smtp_host": "s", "imap_host": "i"}]


class FakeInboxKit:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def handler(self, req):
        self.calls.append((req.method, req.url.path, dict(req.url.params), req.headers.get("x-workspace-id"),
                           req.headers.get("authorization")))
        if self.fail:
            return httpx.Response(500, json={"error": True})
        if req.url.path == "/v1/api/mailboxes/status":
            uids = json.loads(req.content)["uids"]
            return httpx.Response(200, json={"error": False, "mailboxes": [
                {"uid": u, "status": {"mb-1": "active", "mb-2": "suspended"}[u]} for u in uids]})
        if req.url.path == "/v1/api/warmup/details":
            uid = req.url.params["uid"]
            if uid == "mb-2":
                return httpx.Response(404, json={"error": True, "message": "No warmup"})
            return httpx.Response(200, json={"error": False, "subscription": {
                "status": "active", "cached_stats": {"health_score": 91.6, "inbox_rate": 95}}})
        return httpx.Response(404)


def api(fake, ws="ws-1"):
    client = JsonClient(inboxkit.BASE_URL, {"Authorization": "Bearer ik", "X-Workspace-Id": ws}, vendor="InboxKit",
                        http=httpx.Client(transport=httpx.MockTransport(fake.handler)), retries=0,
                        sleep=lambda s: None)
    return inboxkit.InboxKit("ik", ws, client=client)


def sender(tmp_path, clock):
    return NativeSender(tmp_path / "acme" / "native", mailboxes_from_json(json.dumps(BOUGHT)),
                        clock=lambda: clock["t"], rng=random.Random(1))


def test_warmup_scores_and_status_come_from_inboxkit(tmp_path):
    clock = {"t": T0}
    s, fake = sender(tmp_path, clock), FakeInboxKit()
    out = inboxkit.sync(s, "acme", api=api(fake))
    assert out == {"checked": 2, "scores": 1, "errors": 0}
    accts = {a.email: a for a in s.list_accounts()}
    assert accts["dana@trynorthwind.com"].warmup_score == 92          # from InboxKit
    assert accts["sam@trynorthwind.com"].warmup_score == 70           # no warmup there: the saved score stays
    assert accts["own@getnorthwind.com"].warmup_score is None and accts["dana@trynorthwind.com"].raw["source"] == "layveo"
    state = json.loads((tmp_path / "acme" / "native" / "mailboxes.json").read_text())
    assert state["sam@trynorthwind.com"]["provider_status"] == "suspended"
    assert state["sam@trynorthwind.com"]["warmup_status"] == "none"
    assert any("sam@trynorthwind.com: the mailbox provider reports it suspended" in w
               for w in s.mailbox_health()["warnings"])
    n = len(fake.calls)
    assert inboxkit.sync(s, "acme", api=api(fake))["checked"] == 0     # read at most every 6 hours
    assert len(fake.calls) == n
    clock["t"] += timedelta(hours=7)
    assert inboxkit.sync(s, "acme", api=api(fake))["checked"] == 2


def test_inboxkit_being_down_never_stops_a_run(tmp_path):
    s = sender(tmp_path, {"t": T0})
    out = inboxkit.sync(s, "acme", api=api(FakeInboxKit(fail=True)))
    assert out["errors"] == 3 and out["checked"] == 0
    assert all(a.warmup_score in (None, 70) for a in s.list_accounts())


def test_sync_needs_the_key_and_the_workspace(tmp_path, monkeypatch):
    s = sender(tmp_path, {"t": T0})
    monkeypatch.delenv("INBOXKIT_API_KEY", raising=False)
    assert inboxkit.sync(s, "acme")["skipped"] == "no INBOXKIT_API_KEY"
    monkeypatch.setenv("INBOXKIT_API_KEY", "ik")
    assert "workspace" in inboxkit.sync(s, "acme")["skipped"]
    (tmp_path / "acme" / "inboxkit.json").write_text(json.dumps({"workspace_uid": "ws-9"}))
    assert inboxkit.workspace_uid(tmp_path / "acme") == "ws-9"
    no_bought = NativeSender(tmp_path / "b" / "native", mailboxes_from_json(json.dumps(BOUGHT[2:])))
    assert inboxkit.sync(no_bought, "acme") == {"checked": 0, "scores": 0, "errors": 0}


def test_requests_carry_the_workspace(tmp_path):
    fake = FakeInboxKit()
    inboxkit.sync(sender(tmp_path, {"t": T0}), "acme", api=api(fake))
    assert {c[3] for c in fake.calls} == {"ws-1"} and {c[4] for c in fake.calls} == {"Bearer ik"}
    assert inboxkit.InboxKit("ik", "").api.headers.get("X-Workspace-Id") is None


# --------------------------------------------------------------------------- gtm senders-check
@pytest.fixture
def env(monkeypatch):
    for name in ("GTM_SENDER", "GTM_SENDER_ACME", "INSTANTLY_API_KEY", "INSTANTLY_API_KEY_ACME", "SMARTLEAD_API_KEY",
                 "SMARTLEAD_API_KEY_ACME", "MAILBOXES", "MAILBOXES_ACME", "INBOXKIT_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_senders_check_native_signs_every_mailbox_in_and_prints_no_secret(env, tmp_path, capsys):
    env.setenv("GTM_SENDER_ACME", "native")
    boxes = [*BOUGHT[:1], {"email": "g@getnorthwind.com", "auth": "google_oauth", "refresh_token": "1//secret-rt"}]
    env.setenv("MAILBOXES_ACME", json.dumps(boxes))

    def smtp_check(box):
        if box.oauth:
            from gtm.providers.native import OAuthError
            raise OAuthError(f"{box.email}: OAuth sign-in failed (invalid_grant): connect the mailbox again")

    rows = senders.check("acme", Settings(data_dir=tmp_path), smtp_check=smtp_check, imap_check=lambda b: None)
    by = {r["name"]: r for r in rows}
    assert by["sending engine"]["detail"].startswith("Layveo built-in")
    assert by["mailbox dana@trynorthwind.com"]["ok"] and "layveo" in by["mailbox dana@trynorthwind.com"]["detail"]
    bad = by["mailbox g@getnorthwind.com"]
    assert not bad["ok"] and "Google sign-in" in bad["detail"] and "SMTP sign-in refused" in bad["detail"]
    assert by["Layveo Mailboxes"]["ok"] is False                      # no INBOXKIT_API_KEY
    assert all("1//secret-rt" not in r["detail"] and "pw" not in r["detail"].split() for r in rows)

    from gtm import cli
    env.setattr(senders, "check", lambda client, settings: rows)
    with pytest.raises(SystemExit):
        cli.cmd_senders_check(type("A", (), {"client": "acme"})(), Settings(data_dir=tmp_path))
    assert "1//secret-rt" not in capsys.readouterr().out


def test_senders_check_smartlead(env, tmp_path):
    env.setenv("GTM_SENDER_ACME", "smartlead")
    rows = senders.check("acme", Settings(data_dir=tmp_path))
    assert [r["name"] for r in rows] == ["sending engine", "Smartlead"] and rows[1]["detail"] == "no API key saved"
    env.setenv("SMARTLEAD_API_KEY_ACME", "sl-key")
    env.setenv("INSTANTLY_API_KEY", "ik")

    class Fine:
        def __init__(self, key):
            assert key == "sl-key"

        def check(self):
            return "key accepted; 3 sending mailboxes (3 healthy)"

    class Accts:
        def __init__(self, key):
            pass

        def list_accounts(self):
            return []

    rows = senders.check("acme", Settings(data_dir=tmp_path), smartlead_factory=Fine, instantly_factory=Accts)
    by = {r["name"]: r for r in rows}
    assert by["Smartlead"]["ok"] and by["Instantly"]["detail"].startswith("verifies emails")
    assert all(r["ok"] for r in rows)


def test_senders_check_defaults_to_instantly(env, tmp_path):
    rows = senders.check("acme", Settings(data_dir=tmp_path))
    assert "default" in rows[0]["detail"] and rows[1] == {"name": "Instantly", "ok": False,
                                                          "detail": "no API key saved"}
