"""Load the API keys and settings saved on the GTM Engine admin page (app.layveo.com/admin/keys) into a
GitHub Actions job, and talk to the gtm-engine-worker gateway.

No secret is stored in GitHub. The job asks GitHub for an OIDC identity token (needs
`permissions: id-token: write`) and sends it to the gtm-engine-worker Edge Function, which
checks it really comes from this repository's main branch and returns the keys.

A Layveo server (gtm/server_worker.py) signs in with its own token instead: GTM_WORKER_TOKEN, made once on
Admin → Server workers and kept in /etc/layveo-worker.env. The gateway stores only its SHA-256 hash.

    python -m gtm.worker_env     # writes the keys to $GITHUB_ENV, masked in the logs
"""

from __future__ import annotations

import os
import re
import sys

import httpx2 as httpx

AUDIENCE = "gtm-engine-worker"
NAME = re.compile(r"^[A-Z][A-Z0-9_]{0,80}$")
# Values never shown in a job log: API keys, OAuth client secrets and refresh tokens, passwords, mailboxes.
SECRET_NAME = re.compile(r"API_KEY|SECRET|TOKEN|PASSWORD|MAILBOXES")
MAILBOX_SECRETS = ("password", "refresh_token", "access_token", "client_secret")   # fields inside a mailboxes list


def _oidc_token() -> str:
    url, bearer = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_URL"), os.environ.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN")
    if not url or not bearer:
        raise SystemExit("No GitHub identity token: run inside GitHub Actions with `permissions: id-token: write`.")
    r = httpx.get(url, params={"audience": AUDIENCE}, headers={"Authorization": f"Bearer {bearer}"}, timeout=30)
    r.raise_for_status()
    return r.json()["value"]


def _bearer() -> str:
    """A Layveo server's token (GTM_WORKER_TOKEN, made on Admin → Server workers) or, inside GitHub Actions,
    GitHub's identity token."""
    token = os.environ.get("GTM_WORKER_TOKEN", "").strip()
    return token or _oidc_token()


def call(action: str, **body) -> dict:
    url = os.environ.get("GTM_WORKER_URL")
    if not url:
        raise SystemExit("Set GTM_WORKER_URL to the gtm-engine-worker function URL.")
    r = httpx.post(url, json={"action": action, **body}, timeout=60,
                   headers={"Authorization": f"Bearer {_bearer()}"})
    if r.status_code != 200:
        raise SystemExit(f"Worker gateway refused {action}: {r.status_code} {r.text[:200]}")
    return r.json()


def fetch() -> dict[str, str]:
    """Keys and settings from the page, as environment-variable name -> value."""
    data = call("secrets")
    values = {row["name"]: row["value"] for row in data.get("keys") or []}
    values.update({row["key"]: row["value"] for row in data.get("settings") or []})
    return {k: v for k, v in ((k, _one_line(k, v)) for k, v in values.items())
            if NAME.match(k) and v and "\n" not in v}


def _one_line(name: str, value: str) -> str:
    """Mailbox lists (MAILBOXES_<CLIENT>, SEED_MAILBOXES) may be saved pretty-printed; a job's environment
    takes one line per value, so they are compacted. Other values are left as they are."""
    import json
    if "MAILBOXES" in name and isinstance(value, str) and "\n" in value:
        try:
            return json.dumps(json.loads(value), separators=(",", ":"))
        except ValueError:
            return value
    return value


def masks(values: dict[str, str]) -> list[str]:
    """Every value to hide in the job log: whole secret values, and each password, refresh token or access
    token inside a mailboxes list (MAILBOXES, MAILBOXES_<CLIENT>, SEED_MAILBOXES)."""
    import json
    out = []
    for name, value in values.items():
        if not SECRET_NAME.search(name):
            continue
        out.append(value)
        if "MAILBOXES" in name:
            try:
                out += [str(b[k]) for b in json.loads(value) if isinstance(b, dict)
                        for k in MAILBOX_SECRETS if b.get(k)]
            except (ValueError, TypeError):
                pass
    return out


def main() -> None:
    values = fetch()
    target = os.environ.get("GITHUB_ENV")
    for value in masks(values):
        print(f"::add-mask::{value}")              # never shown in the job log
    if target:
        with open(target, "a") as f:
            for name, value in values.items():
                f.write(f"{name}={value}\n")
    names = sorted(values)
    print(f"Loaded {len(names)} values from the GTM Engine page: {', '.join(names) or 'none'}")
    if not names:
        sys.exit("Nothing saved on the GTM Engine page yet.")


if __name__ == "__main__":
    main()
