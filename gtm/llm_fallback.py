"""A second AI provider for when Claude cannot answer: ChatGPT (OpenAI) or DeepSeek.

Claude stays the primary. `FallbackLLM` wraps `ClaudeLLM` with the same two calls and sends a call to the
fallback when Claude is out of credit, refuses the key (authentication, permission, billing), or is
overloaded / failing (5xx, connection trouble) after the SDK's own retries. Out of credit and a refused key
last for the run, so every later call goes straight to the fallback without asking Anthropic again.

Both providers speak the OpenAI chat-completions protocol, so one small `httpx` client covers them.

Settings (environment, or saved on the GTM Engine page; NAME_<CLIENT> wins over NAME):
  GTM_LLM_FALLBACK        openai | deepseek | empty (no fallback: the engine behaves as before)
  GTM_LLM_FALLBACK_MODEL  model id; defaults below
  OPENAI_API_KEY / DEEPSEEK_API_KEY
  GTM_LLM_FALLBACK_PRICES optional JSON {"model": [input, output, cached input]} in US$ per million tokens
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from collections import Counter
from dataclasses import dataclass
from typing import TypeVar

import httpx2 as httpx
from pydantic import BaseModel, ValidationError

from gtm import activity
from gtm.config import Settings
from gtm.llm import LLMError, OutOfCredit, is_out_of_credit

log = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)


@dataclass(frozen=True)
class Provider:
    name: str            # "openai" | "deepseek"
    label: str           # what people read
    base_url: str
    key_name: str
    default_model: str
    json_schema: bool    # strict structured outputs (OpenAI) vs. JSON mode with the schema in the prompt
    max_output: int      # the most output tokens the default model takes


PROVIDERS = {
    "openai": Provider("openai", "ChatGPT (OpenAI)", "https://api.openai.com/v1", "OPENAI_API_KEY",
                       "gpt-4.1", json_schema=True, max_output=32_768),
    "deepseek": Provider("deepseek", "DeepSeek", "https://api.deepseek.com", "DEEPSEEK_API_KEY",
                         "deepseek-chat", json_schema=False, max_output=8_192),
}

# US$ per million tokens (input, output, cached input). Approximate list prices, used for the spending
# limits and the spend report; override with GTM_LLM_FALLBACK_PRICES. An unknown model costs as its
# provider's default model.
FALLBACK_PRICES = {
    "gpt-4.1": (2.00, 8.00, 0.50),
    "gpt-4.1-mini": (0.40, 1.60, 0.10),
    "gpt-4o": (2.50, 10.00, 1.25),
    "gpt-5": (1.25, 10.00, 0.125),
    "gpt-5-mini": (0.25, 2.00, 0.025),
    "deepseek-chat": (0.28, 0.42, 0.028),
    "deepseek-reasoner": (0.28, 0.42, 0.028),
}
REASONING_MODEL = re.compile(r"^(o\d|gpt-5)")   # OpenAI models that take `reasoning_effort`
NO_WEB_NOTE = ("[Note: written by {label} ({model}) while Claude was unavailable. No web search was done; "
               "these notes come only from the prompt and the model's own knowledge.]")
RESEARCH_SYSTEM_ADD = ("\n\nYou have no web search or web fetch tools in this run. Answer from the material "
                       "given and what you already know. Do not invent facts, URLs or sources; if you know "
                       "nothing reliable, say so as the instructions above ask.")
RETRIES = 2          # extra attempts on 429 / 5xx / connection trouble


class FallbackUnavailable(RuntimeError):
    """The fallback provider itself cannot answer (no key, key refused, no balance, down)."""


def _price(model: str, provider: Provider) -> tuple[float, float, float]:
    table = dict(FALLBACK_PRICES)
    try:
        for name, value in json.loads(os.environ.get("GTM_LLM_FALLBACK_PRICES") or "{}").items():
            table[name] = tuple(float(v) for v in value)[:3] + (0.0,) * (3 - len(value))
    except (ValueError, TypeError, AttributeError):
        log.warning("GTM_LLM_FALLBACK_PRICES is not valid JSON; using the built-in prices")
    return table.get(model) or table[provider.default_model]


def fallback_cost(usage: dict | None, model: str, provider: Provider) -> float:
    """Approximate US$ cost of one chat-completions answer's `usage`."""
    if not usage:
        return 0.0
    inp, out, cached = _price(model, provider)
    prompt = int(usage.get("prompt_tokens") or 0)
    hit = int((usage.get("prompt_tokens_details") or {}).get("cached_tokens")
              or usage.get("prompt_cache_hit_tokens") or 0)          # OpenAI / DeepSeek spell it differently
    hit = min(hit, prompt)
    return ((prompt - hit) * inp + hit * cached + int(usage.get("completion_tokens") or 0) * out) / 1_000_000


def strict_effort(effort: str) -> str:
    return {"max": "high", "xhigh": "high", "minimal": "low"}.get(effort, effort) \
        if effort in ("low", "medium", "high", "max", "xhigh", "minimal") else "medium"


class OpenAICompatLLM:
    """OpenAI-style chat completions (OpenAI, DeepSeek) behind the engine's LLM interface."""

    def __init__(self, provider: Provider, api_key: str, model: str | None = None, settings: Settings | None = None,
                 http: httpx.Client | None = None, sleep=time.sleep):
        self.provider, self.model = provider, (model or provider.default_model).strip()
        self.settings = settings or Settings()
        self._key = api_key
        self.http = http or httpx.Client(timeout=self.settings.request_timeout_s)
        self.sleep = sleep
        self.cost_usd = 0.0
        self.cost_by_task: Counter[str] = Counter()

    @property
    def label(self) -> str:
        return self.provider.label

    # ------------------------------------------------------------------ transport
    def _post(self, body: dict, what: str) -> dict:
        url = self.provider.base_url.rstrip("/") + "/chat/completions"
        headers = {"Authorization": f"Bearer {self._key}", "Content-Type": "application/json"}
        last = ""
        for attempt in range(RETRIES + 1):
            try:
                with activity.waiting(self.provider.label, what):
                    r = self.http.post(url, json=body, headers=headers)
            except httpx.HTTPError as exc:      # connection trouble, timeouts
                last = f"{type(exc).__name__}"
                if attempt < RETRIES:
                    self.sleep(2 ** attempt)
                    continue
                raise FallbackUnavailable(f"{self.provider.label} could not be reached ({last})") from None
            if r.status_code < 300:
                return r.json()
            detail = _error_text(r)
            if r.status_code in (401, 403):
                raise FallbackUnavailable(f"{self.provider.label} refused the key ({r.status_code})")
            if r.status_code == 402:
                raise FallbackUnavailable(f"{self.provider.label} account has no balance ({detail})")
            if r.status_code == 429 and "quota" in detail.lower():
                raise FallbackUnavailable(f"{self.provider.label} account is out of quota ({detail})")
            if (r.status_code == 429 or r.status_code >= 500) and attempt < RETRIES:
                self.sleep(2 ** attempt)
                continue
            if r.status_code == 429 or r.status_code >= 500:
                raise FallbackUnavailable(f"{self.provider.label} is busy or failing ({r.status_code})")
            raise LLMError(f"{self.provider.label} rejected the request ({r.status_code}: {detail})")
        raise FallbackUnavailable(f"{self.provider.label} failed ({last})")   # pragma: no cover

    def _body(self, system: str, messages: list[dict], effort: str, *, json_format: dict | None) -> dict:
        body: dict = {"model": self.model, "messages": [{"role": "system", "content": system}, *messages]}
        limit = min(self.settings.max_tokens, self.provider.max_output)
        if self.provider.name == "openai":
            body["max_completion_tokens"] = limit
            if REASONING_MODEL.match(self.model):
                body["reasoning_effort"] = strict_effort(effort)
        else:
            body["max_tokens"] = limit
        if json_format:
            body["response_format"] = json_format
        return body

    def _answer(self, data: dict, task: str) -> str:
        self._charge(task, data.get("usage"))
        choice = (data.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        if message.get("refusal"):
            raise LLMError(f"{self.provider.label} declined the request.")
        if choice.get("finish_reason") == "length":
            raise LLMError(f"{self.provider.label} output hit its token limit; split the task.")
        if choice.get("finish_reason") == "content_filter":
            raise LLMError(f"{self.provider.label} declined the request (content filter).")
        return (message.get("content") or "").strip()

    def _charge(self, task: str, usage: dict | None) -> None:
        cost = fallback_cost(usage, self.model, self.provider)
        self.cost_usd += cost
        self.cost_by_task[f"{task}/{self.model}"] += cost

    # ------------------------------------------------------------------ the two calls
    def structured(self, *, system: str, prompt: str, schema: type[T], effort: str) -> T:
        task = schema.__name__
        json_schema = schema.model_json_schema()
        if self.provider.json_schema:
            fmt = {"type": "json_schema", "json_schema": {"name": re.sub(r"[^A-Za-z0-9_-]", "_", task)[:64],
                                                          "schema": json_schema, "strict": False}}
            sys_text = system
        else:   # JSON mode: the word "json" and the shape must be in the prompt
            fmt = {"type": "json_object"}
            sys_text = (f"{system}\n\nAnswer with one JSON object only, no prose and no code fences. It must "
                        f"validate against this JSON schema:\n{json.dumps(json_schema, separators=(',', ':'))}")
        messages = [{"role": "user", "content": prompt}]
        error = ""
        for attempt in range(2):          # one retry with the validation error
            text = self._answer(self._post(self._body(sys_text, messages, effort, json_format=fmt), task), task)
            try:
                return schema.model_validate_json(_strip_fences(text))
            except ValidationError as exc:
                error = str(exc)[:2000]
            log.warning("%s from %s did not validate (attempt %d): %s", task, self.provider.label, attempt + 1,
                        error[:300])
            messages = [*messages, {"role": "assistant", "content": text or "(empty)"},
                        {"role": "user", "content": "That answer did not validate against the schema:\n" + error
                         + "\nSend the corrected JSON object only."}]
        raise LLMError(f"{self.provider.label} gave no valid {task} after a retry: {error[:300]}")

    def research(self, *, system: str, prompt: str, effort: str, task: str = "research") -> str:
        body = self._body(system + RESEARCH_SYSTEM_ADD, [{"role": "user", "content": prompt}], effort,
                          json_format=None)
        text = self._answer(self._post(body, "research (no web search)"), task)
        if not text:
            raise LLMError(f"{self.provider.label} research returned no text.")
        return NO_WEB_NOTE.format(label=self.provider.label, model=self.model) + "\n\n" + text

    def check(self) -> str:
        """A free read call (GET /models) that proves the key works."""
        r = self.http.get(self.provider.base_url.rstrip("/") + "/models",
                          headers={"Authorization": f"Bearer {self._key}"})
        if r.status_code in (401, 403):
            raise FallbackUnavailable(f"key refused by {self.provider.label}")
        if r.status_code >= 300:
            raise FallbackUnavailable(f"{self.provider.label} answered {r.status_code}")
        ids = [m.get("id") for m in (r.json().get("data") or []) if isinstance(m, dict)]
        has = "" if not ids else (f"; {self.model} available" if self.model in ids
                                  else f"; {self.model} is not in this account's model list")
        return f"accepted by {self.provider.label}{has}"


def _error_text(r) -> str:
    try:
        err = r.json().get("error")
        return str(err.get("message") if isinstance(err, dict) else err)[:200]
    except (ValueError, AttributeError):
        return r.text[:200]


def _strip_fences(text: str) -> str:
    text = text.strip()
    m = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.S)
    return m.group(1) if m else text


# ---------------------------------------------------------------------------------------------- routing
STICKY_CLASSES = ("AuthenticationError", "PermissionDeniedError", "PaymentRequiredError", "OrganizationOnHoldError",
                  "EnforcedSpendLimitReachedError", "ContractSpendLimitReachedError",
                  "LinkedOrganizationSpendLimitReachedError")


def claude_failure(exc: BaseException) -> str | None:
    """Why a Claude error should go to the fallback: 'credit' / 'refused' (for the rest of the run),
    'down' (this call only), or None (a real answer problem: keep Claude's error)."""
    if is_out_of_credit(exc):
        return "credit"
    import anthropic
    if type(exc).__name__ in STICKY_CLASSES or (
            isinstance(exc, anthropic.APIStatusError) and exc.status_code in (401, 402, 403)):
        return "refused"
    if isinstance(exc, anthropic.InternalServerError) or isinstance(exc, anthropic.APIConnectionError) or (
            isinstance(exc, anthropic.APIStatusError) and (exc.status_code >= 500 or exc.status_code == 429)):
        return "down"
    return None


REASONS = {"credit": "Claude is out of credit", "refused": "Claude's key was refused",
           "down": "Claude is busy or down"}


class FallbackLLM:
    """Claude first; the fallback when Claude cannot answer. Same interface as ClaudeLLM."""

    def __init__(self, claude, fallback: OpenAICompatLLM):
        self.claude, self.fallback = claude, fallback
        self.claude_off: str | None = None          # 'credit' / 'refused': Claude is skipped for the run
        self.fallback_broken: str | None = None     # the fallback failed for good: never asked again
        self.out_of_credit = False                  # no AI at all (Claude out and no working fallback)
        self.notices: list[str] = []                # one line each, for the run report

    # what autopilot / jobs read
    @property
    def settings(self):
        return self.claude.settings

    @property
    def cost_usd(self) -> float:
        return float(getattr(self.claude, "cost_usd", 0) or 0) + self.fallback.cost_usd

    @property
    def cost_by_task(self) -> Counter:
        return Counter(getattr(self.claude, "cost_by_task", None) or {}) + self.fallback.cost_by_task

    @property
    def notice(self) -> str:
        return " ".join(self.notices)

    def structured(self, *, system: str, prompt: str, schema: type[T], effort: str) -> T:
        return self._call("structured", dict(system=system, prompt=prompt, schema=schema, effort=effort))

    def research(self, *, system: str, prompt: str, effort: str, task: str = "research") -> str:
        return self._call("research", dict(system=system, prompt=prompt, effort=effort, task=task))

    def _call(self, method: str, kw: dict):
        if self.out_of_credit:
            raise OutOfCredit()
        if self.claude_off and self.fallback_broken:
            raise LLMError(f"{REASONS[self.claude_off]} and the fallback failed: {self.fallback_broken}")
        why = self.claude_off
        if not why:
            try:
                return getattr(self.claude, method)(**kw)
            except Exception as exc:  # noqa: BLE001 - sorted below
                why = claude_failure(exc)
                if why is None or self.fallback_broken:
                    if why == "credit":
                        self.out_of_credit = True
                    raise
                if why in ("credit", "refused"):
                    self.claude_off = why
                    log.warning("%s: every later AI call in this run goes to %s", REASONS[why], self.fallback.label)
                else:
                    log.warning("%s (%s); this call goes to %s", REASONS[why], type(exc).__name__,
                                self.fallback.label)
                claude_exc = exc
        else:
            claude_exc = None
        # Outside the except block, so a fallback error never carries Claude's credit error as its context.
        return self._on_fallback(method, kw, why, claude_exc)

    def _on_fallback(self, method: str, kw: dict, why: str, claude_exc: BaseException | None):
        try:
            result = getattr(self.fallback, method)(**kw)
        except FallbackUnavailable as fb:
            self.fallback_broken = str(fb)
            log.warning("Fallback unavailable: %s", fb)
            if why == "credit":
                self.out_of_credit = True
                raise OutOfCredit(f"{OutOfCredit().args[0]}; the fallback failed too: {fb}") from None
            if claude_exc is not None:
                raise claude_exc from None
            raise LLMError(f"{REASONS[why]} and the fallback failed: {fb}") from None
        line = (f"{REASONS[why]}; writing with {self.fallback.label} ({self.fallback.model}) instead"
                if why in ("credit", "refused") else
                f"{REASONS[why]}; some answers came from {self.fallback.label} ({self.fallback.model})")
        if line not in self.notices:
            self.notices.append(line)
        return result


# ---------------------------------------------------------------------------------------------- building
def _optional(name: str, client: str | None) -> str:
    from gtm.config import secret
    try:
        return secret(name, client).strip()
    except ValueError:
        return ""


def fallback_from_env(settings: Settings, client: str | None = None,
                      http: httpx.Client | None = None) -> OpenAICompatLLM | None:
    """The fallback provider configured for this client, or None (not chosen, unknown, or no key)."""
    choice = _optional("GTM_LLM_FALLBACK", client).lower()
    if choice in ("chatgpt", "gpt"):
        choice = "openai"
    provider = PROVIDERS.get(choice)
    if provider is None:
        if choice and choice not in ("none", "off", "0"):
            log.warning("GTM_LLM_FALLBACK=%r is not openai or deepseek; no fallback", choice)
        return None
    key = _optional(provider.key_name, client)
    if not key:
        log.warning("GTM_LLM_FALLBACK=%s but %s is not set; no fallback", choice, provider.key_name)
        return None
    model = _optional("GTM_LLM_FALLBACK_MODEL", client) or provider.default_model
    return OpenAICompatLLM(provider, key, model, settings, http=http)


def make_llm(settings: Settings, client: str | None = None, claude=None, http: httpx.Client | None = None):
    """The LLM every pipeline uses: plain ClaudeLLM, wrapped in FallbackLLM when a fallback is configured."""
    if claude is None:
        from gtm.llm import ClaudeLLM
        claude = ClaudeLLM(settings)
    fb = fallback_from_env(settings, client, http=http)
    return FallbackLLM(claude, fb) if fb else claude
