import json
import random
import smtplib
from datetime import datetime, timedelta, timezone

import pytest

from gtm import worker_env
from gtm.providers import native
from gtm.providers.native import (Mailbox, NativeSender, OAuthError, OAuthUnavailable, TokenCache, imap_sign_in,
                                  is_auth_error, mailboxes_from_json, smtp_sign_in, xoauth2)

UTC = timezone.utc
ENV = {"GOOGLE_CALENDAR_CLIENT_ID": "gid", "GOOGLE_CALENDAR_CLIENT_SECRET": "gsec",
       "MS_CALENDAR_CLIENT_ID": "mid", "MS_CALENDAR_CLIENT_SECRET": "msec", "MS_CALENDAR_TENANT": "contoso"}
GOOGLE = {"email": "Dana@Getnorthwind.com", "name": "Dana Reyes", "auth": "google_oauth",
          "refresh_token": "1//refresh-google", "daily_limit": 20, "source": "google", "added_by": "x"}
MICROSOFT = {"email": "sam@getnorthwind.com", "auth": "microsoft_oauth", "refresh_token": "ms-refresh",
             "source": "microsoft"}


class Poster:
    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = []

    def __call__(self, url, form):
        self.calls.append((url, dict(form)))
        a = self.answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


def test_oauth_entries_get_the_provider_servers_and_hide_their_token():
    g, m, p = mailboxes_from_json(json.dumps([GOOGLE, MICROSOFT, {"email": "x@y.com", "password": "pw",
                                                                "smtp_host": "s", "imap_host": "i"}]))
    assert (g.email, g.auth, g.smtp_host, g.smtp_port, g.imap_host, g.imap_port) == \
        ("dana@getnorthwind.com", "google_oauth", "smtp.gmail.com", 587, "imap.gmail.com", 993)
    assert (m.smtp_host, m.imap_host) == ("smtp.office365.com", "outlook.office365.com")
    assert g.oauth and not p.oauth and p.auth == "password" and "refresh" not in repr(g)
    with pytest.raises(ValueError, match="unknown auth"):
        mailboxes_from_json(json.dumps([{"email": "a@b.com", "auth": "magic"}]))


def test_google_token_is_refreshed_once_and_cached_until_it_expires():
    clock = Clock()
    post = Poster([(200, {"access_token": "ya29.one", "expires_in": 3599}),
                   (200, {"access_token": "ya29.two", "expires_in": 3599})])
    tokens = TokenCache(post=post, clock=clock, env=ENV)
    box = mailboxes_from_json(json.dumps([GOOGLE]))[0]
    assert tokens.token(box) == "ya29.one" and tokens.token(box) == "ya29.one"
    assert len(post.calls) == 1
    url, form = post.calls[0]
    assert url == "https://oauth2.googleapis.com/token"
    assert form == {"client_id": "gid", "client_secret": "gsec", "grant_type": "refresh_token",
                    "refresh_token": "1//refresh-google"}
    clock.t += 3600
    assert tokens.token(box) == "ya29.two" and len(post.calls) == 2


def test_microsoft_token_uses_the_tenant_and_mail_scopes():
    post = Poster([(200, {"access_token": "eyJ.ms", "expires_in": 3600})])
    box = mailboxes_from_json(json.dumps([MICROSOFT]))[0]
    assert TokenCache(post=post, env=ENV).token(box) == "eyJ.ms"
    url, form = post.calls[0]
    assert url == "https://login.microsoftonline.com/contoso/oauth2/v2.0/token"
    assert "https://outlook.office.com/SMTP.Send" in form["scope"] and "IMAP.AccessAsUser.All" in form["scope"]
    post = Poster([(200, {"access_token": "t"})])
    TokenCache(post=post, env={**ENV, "MS_CALENDAR_TENANT": ""}).token(box)
    assert "/common/oauth2" in post.calls[0][0]


def test_a_refused_refresh_is_a_sign_in_failure_and_an_outage_is_not():
    box = mailboxes_from_json(json.dumps([GOOGLE]))[0]
    with pytest.raises(OAuthError) as e:
        TokenCache(post=Poster([(400, {"error": "invalid_grant"})]), env=ENV).token(box)
    assert is_auth_error(e.value) and "invalid_grant" in str(e.value) and "1//refresh" not in str(e.value)
    with pytest.raises(OAuthUnavailable) as e:
        TokenCache(post=Poster([(503, {})]), env=ENV).token(box)
    assert not is_auth_error(e.value)
    with pytest.raises(OAuthUnavailable) as e:
        TokenCache(post=Poster([OSError("dns")]), env=ENV).token(box)
    assert not is_auth_error(e.value)
    with pytest.raises(OAuthUnavailable, match="Google OAuth app is not set up"):
        TokenCache(post=Poster([]), env={}).token(box)
    with pytest.raises(OAuthError):
        TokenCache(post=Poster([]), env=ENV).token(Mailbox(email="a@b.com", auth="google_oauth"))


class FakeServer:
    def __init__(self, refuse=False):
        self.log, self.refuse = [], refuse

    def ehlo_or_helo_if_needed(self):
        self.log.append("ehlo")

    def auth(self, mech, authobject):
        self.log.append(("auth", mech, authobject()))
        if self.refuse:
            assert authobject(b'{"status":"400"}') == ""
            raise smtplib.SMTPAuthenticationError(535, b"5.7.8 Username and Password not accepted")

    def login(self, user, password):
        self.log.append(("login", user, password))


def test_smtp_signs_in_with_xoauth2_or_a_password():
    tokens = TokenCache(post=Poster([(200, {"access_token": "ya29.a"}), (200, {"access_token": "ya29.b"})]), env=ENV)
    box = mailboxes_from_json(json.dumps([GOOGLE]))[0]
    server = FakeServer()
    smtp_sign_in(server, box, tokens)
    assert server.log == ["ehlo", ("auth", "XOAUTH2", "user=dana@getnorthwind.com\x01auth=Bearer ya29.a\x01\x01")]
    refused = FakeServer(refuse=True)
    with pytest.raises(smtplib.SMTPAuthenticationError) as e:
        smtp_sign_in(refused, box, tokens)
    assert is_auth_error(e.value)
    smtp_sign_in(FakeServer(), box, tokens)                       # a refused token is not reused
    assert len(tokens.post.calls) == 2
    pw = FakeServer()
    smtp_sign_in(pw, Mailbox(email="x@y.com", password="pw", smtp_host="s", imap_host="i"), tokens)
    assert pw.log == [("login", "x@y.com", "pw")]


def test_imap_authenticates_with_xoauth2():
    seen = []

    class Conn:
        def authenticate(self, mech, fn):
            seen.append((mech, fn(b"")))

    box = mailboxes_from_json(json.dumps([MICROSOFT]))[0]
    imap_sign_in(Conn(), box, TokenCache(post=Poster([(200, {"access_token": "eyJ"})]), env=ENV))
    assert seen == [("XOAUTH2", xoauth2("sam@getnorthwind.com", "eyJ").encode())]


def test_the_real_smtp_transport_uses_starttls_then_xoauth2(monkeypatch):
    log = []

    class SMTP:
        def __init__(self, host, port, timeout):
            log.append(("connect", host, port))

        def ehlo(self):
            log.append("ehlo")

        def starttls(self):
            log.append("starttls")

        def ehlo_or_helo_if_needed(self):
            pass

        def auth(self, mech, authobject):
            log.append(("auth", mech))

        def send_message(self, msg):
            log.append("send")

        def quit(self):
            log.append("quit")

    monkeypatch.setattr(native.smtplib, "SMTP", SMTP)
    tokens = TokenCache(post=Poster([(200, {"access_token": "t"})]), env=ENV)
    box = mailboxes_from_json(json.dumps([GOOGLE]))[0]
    native.SmtpTransport(tokens).check(box)
    assert log == [("connect", "smtp.gmail.com", 587), "ehlo", "starttls", "ehlo", ("auth", "XOAUTH2"), "quit"]


class TokenSmtp:
    """Signs in like the real transport (token first), sends nothing."""

    def __init__(self, tokens):
        self.tokens, self.sent = tokens, []

    def send(self, box, msg):
        if box.oauth:
            self.tokens.token(box)
        self.sent.append(box.email)


class NoImap:
    def fetch_since(self, box, last_uid):
        return [], last_uid


def test_a_revoked_google_mailbox_is_suspended_and_its_leads_move(tmp_path):
    from conftest import make_sequence

    from gtm.operator import build_campaign
    from gtm.schemas import CampaignBrief
    clock = {"t": datetime(2026, 12, 15, 15, 0, tzinfo=UTC)}
    boxes = mailboxes_from_json(json.dumps([
        {**GOOGLE, "warmup_score": 95, "daily_limit": 5},
        {"email": "pat@getnorthwind.com", "password": "pw", "smtp_host": "s", "imap_host": "i", "warmup_score": 95,
         "daily_limit": 5}]))
    tokens = TokenCache(post=Poster([(400, {"error": "invalid_grant"})] * 5), env=ENV)
    s = NativeSender(tmp_path / "native", boxes, smtp=TokenSmtp(tokens), imap=NoImap(), clock=lambda: clock["t"],
                     rng=random.Random(1))
    payload = build_campaign(name="c", seq=make_sequence(), brief=CampaignBrief(name="c", goal="g",
                                                                                 offer_or_lead_magnet="o"),
                             senders=[b.email for b in boxes], daily_limit=5)
    cid = s.create_campaign(payload)
    s.add_leads(cid, [{"email": f"p{i}@co{i}.com", "first_name": "P", "custom_variables": {"personal_line": "x"}}
                      for i in range(4)])
    s.activate(cid)
    for _ in range(3):
        s.tick()
        clock["t"] += timedelta(minutes=16)
    state = json.loads((tmp_path / "native" / "mailboxes.json").read_text())
    assert state["dana@getnorthwind.com"]["status"] == "suspended"
    assert "connect the Google mailbox again" in state["dana@getnorthwind.com"]["reason"]
    assert all(e["mailbox"] == "pat@getnorthwind.com" for e in s._load(cid)["leads"].values()
               if e["status"] == "active")
    assert "refresh" not in (tmp_path / "native" / "mailboxes.json").read_text()


def test_tokens_and_passwords_inside_mailbox_lists_are_masked():
    values = {"MAILBOXES_ACME": json.dumps([GOOGLE, {"email": "a@b.com", "password": "pw1"}]),
              "SEED_MAILBOXES": json.dumps([{**MICROSOFT, "access_token": "at-1"}])}
    masked = set(worker_env.masks(values))
    assert {"1//refresh-google", "pw1", "ms-refresh", "at-1"} <= masked
    assert "dana@getnorthwind.com" not in masked
