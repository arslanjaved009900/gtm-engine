"""Small JSON-over-HTTP client with retries for rate limits and server errors."""

from __future__ import annotations

import logging
import time
from typing import Any, Callable

from gtm import activity
import httpx2 as httpx

from gtm.providers.base import ProviderError

log = logging.getLogger(__name__)

RETRY_STATUSES = {429, 500, 502, 503, 504}


class JsonClient:
    def __init__(self, base_url: str, headers: dict[str, str], *, vendor: str,
                 http: httpx.Client | None = None, retries: int = 4,
                 sleep: Callable[[float], None] = time.sleep):
        self.base_url = base_url.rstrip("/")
        self.headers = headers
        self.vendor = vendor
        self.http = http or httpx.Client(timeout=60)
        self.retries = retries
        self.sleep = sleep

    def request(self, method: str, path: str, *, json: Any = None, params: dict | None = None) -> Any:
        url = f"{self.base_url}{path}"
        for attempt in range(self.retries + 1):
            try:
                with activity.waiting(self.vendor, f"{method} {path}"):
                    r = self.http.request(method, url, headers=self.headers, json=json, params=params)
            except httpx.TransportError as e:
                if attempt == self.retries:
                    raise ProviderError(f"{self.vendor} {method} {path}: {e}") from e
                self.sleep(2 ** attempt)
                continue
            if r.status_code in RETRY_STATUSES and attempt < self.retries:
                wait = float(r.headers.get("retry-after", 2 ** attempt))
                log.info("%s %s %s -> %s, retrying in %.0fs", self.vendor, method, path, r.status_code, wait)
                self.sleep(min(wait, 60))
                continue
            if r.status_code >= 400:
                raise ProviderError(f"{self.vendor} {method} {path} -> {r.status_code}: {r.text[:300]}")
            return r.json() if r.content else {}
        raise ProviderError(f"{self.vendor} {method} {path}: retries exhausted")
