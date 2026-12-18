"""Thin wrapper around the Anthropic SDK used by every agent.

Two calls cover Phase 1:
  * `structured()` - one request whose answer must validate against a Pydantic model.
  * `research()`   - a web-research request using Anthropic's server-side web
                     search and web fetch tools; returns plain-text notes.

Both run on the beta Messages endpoint so they can opt into server-side refusal
fallbacks (`fallbacks="default"`): if a safety classifier declines, the API
re-runs the request on a fallback model inside the same call.
"""

from __future__ import annotations

import logging
from collections import Counter
from typing import Protocol, TypeVar

import anthropic
import pydantic
from pydantic import BaseModel

from gtm import activity
from gtm.config import Settings

log = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

FALLBACK_BETA = "server-side-fallback-2026-07-01"
WEB_TOOLS = [
    {"type": "web_search_20260318", "name": "web_search", "max_uses": 8},
    {"type": "web_fetch_20260318", "name": "web_fetch", "max_uses": 12},
]
# Per-company research before an email: a few searches are enough, and each one is billed.
LIGHT_WEB_TOOLS = [
    {"type": "web_search_20260318", "name": "web_search", "max_uses": 3},
    {"type": "web_fetch_20260318", "name": "web_fetch", "max_uses": 4},
]
MAX_PAUSE_RESUMES = 6


class LLMError(RuntimeError):
    """The model did not produce a usable answer (refusal, truncation, bad output)."""


CREDIT_TEXT = "credit balance is too low"     # what the Anthropic API says when the account has no credit
OUT_OF_CREDIT = f"the Anthropic account is out of credit ({CREDIT_TEXT})"


class OutOfCredit(RuntimeError):
    """The Anthropic account has no credit left. Every AI step waits until it is topped up; the rest of the
    run (finding and checking leads, approved outreach) goes on. Not an LLMError: nothing about the lead or
    the task is wrong, so nothing may be marked failed because of it."""

    def __init__(self, message: str = OUT_OF_CREDIT):
        super().__init__(message)


def is_out_of_credit(exc: BaseException | None) -> bool:
    """Whether an error (or what caused it) is the Anthropic account running out of credit."""
    for _ in range(6):
        if exc is None:
            return False
        if isinstance(exc, OutOfCredit) or CREDIT_TEXT in str(exc).lower():
            return True
        exc = exc.__cause__ or exc.__context__
    return False


class LLM(Protocol):
    def structured(self, *, system: str, prompt: str, schema: type[T], effort: str) -> T: ...

    def research(self, *, system: str, prompt: str, effort: str, task: str = "") -> str: ...


# US$ per million tokens (input, output, cache read), used to report spend on the GTM Engine
# Overview page. Cache writes are 1.25x input; web searches are $10 per 1,000.
PRICES = {
    "claude-opus-5-5": (4.00, 20.00, 0.20),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
}
PRICE_PER_SEARCH = 0.01
# Models that take the server-side refusal fallback; Haiku has none.
FALLBACK_MODELS = {"claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-2", "claude-fable-5-1"}


def usage_cost(usage, model: str = "claude-opus-5-5") -> float:
    """Approximate US$ cost of one response's usage on `model`."""
    if usage is None:
        return 0.0
    inp, out, read = PRICES.get(model, PRICES["claude-opus-5-5"])
    tok = lambda name: getattr(usage, name, 0) or 0  # noqa: E731
    cost = (tok("input_tokens") * inp + tok("output_tokens") * out + tok("cache_read_input_tokens") * read
            + tok("cache_creation_input_tokens") * inp * 1.25) / 1_000_000
    server = getattr(usage, "server_tool_use", None)
    searches = getattr(server, "web_search_requests", 0) or 0 if server is not None else 0
    return cost + searches * PRICE_PER_SEARCH


class ClaudeLLM:
    def __init__(self, settings: Settings, client: anthropic.Anthropic | None = None):
        self.settings = settings
        self.cost_usd = 0.0       # running total for this object, reported per job
        self.cost_by_task: Counter[str] = Counter()   # where the money went: "Assessments/claude-haiku-5-5"
        # Zero-arg client: ANTHROPIC_API_KEY, ANTHROPIC_AUTH_TOKEN or an `ant auth login` profile.
        self.client = client or anthropic.Anthropic(timeout=settings.request_timeout_s)
        self.out_of_credit = False   # once the API says so, every later call fails at once, without a request

    def _no_credit(self, exc: BaseException) -> None:
        """Turn the API's 'credit balance is too low' into OutOfCredit, and remember it for this run."""
        if isinstance(exc, OutOfCredit):
            raise exc
        if is_out_of_credit(exc):
            self.out_of_credit = True
            raise OutOfCredit() from exc

    def _system(self, system: str) -> list[dict]:
        # Agent instructions are stable per agent, so mark them cacheable.
        return [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]

    def route(self, task: str, effort: str) -> tuple[str, str]:
        """(model, effort) for a task: cheap models for high-volume work, the default for the rest."""
        model = self.settings.models.get(task, self.settings.model)
        return model, self.settings.model_efforts.get(task, effort)

    def _fallback_args(self, model: str) -> dict:
        return {"betas": [FALLBACK_BETA], "fallbacks": "default"} if model in FALLBACK_MODELS else {}

    def _charge(self, task: str, model: str, usage) -> None:
        cost = usage_cost(usage, model)
        self.cost_usd += cost
        self.cost_by_task[f"{task}/{model}"] += cost

    def structured(self, *, system: str, prompt: str, schema: type[T], effort: str) -> T:
        if self.out_of_credit:
            raise OutOfCredit()
        try:
            return self._structured(system=system, prompt=prompt, schema=schema, effort=effort)
        except Exception as exc:
            self._no_credit(exc)
            raise

    def _structured(self, *, system: str, prompt: str, schema: type[T], effort: str) -> T:
        task = schema.__name__
        model, routed_effort = self.route(task, effort)
        try:
            with activity.waiting("Claude", task):
                response = self._parse(system, prompt, schema, routed_effort, model,
                                       lean=self.settings.lean_tasks.get(task))
            return self._finish_structured(response, schema, model)
        except anthropic.BadRequestError as exc:
            lean = self.settings.lean_tasks.get(task)
            if not lean or is_out_of_credit(exc):
                return self._escalate(exc, task, system, prompt, schema, effort, model)
            # The lean settings were refused: the same (cheap) model with its usual settings, not the default.
            log.warning("%s lean request refused on %s (%s); retrying with thinking", task, model, exc)
            with activity.waiting("Claude", task):
                response = self._parse(system, prompt, schema, routed_effort, model)
            return self._finish_structured(response, schema, model)
        except (LLMError, pydantic.ValidationError) as exc:
            # A ValidationError here is an answer cut off mid-way (it hit the output limit).
            return self._escalate(exc, task, system, prompt, schema, effort, model)

    def _escalate(self, exc, task, system, prompt, schema, effort, model):
        """The cheaper model (or the lean settings) could not do it: once more on the default model, with
        thinking and the full output limit. A failure on the default model itself is raised."""
        if (model == self.settings.model and task not in self.settings.lean_tasks) or is_out_of_credit(exc):
            raise exc
        log.warning("%s on %s failed (%s); retrying on %s", task, model, exc, self.settings.model)
        with activity.waiting("Claude", task):
            response = self._parse(system, prompt, schema, effort, self.settings.model)
        return self._finish_structured(response, schema, self.settings.model)

    def _parse(self, system, prompt, schema, effort, model=None, lean: int | None = None):
        """`lean`: a sorting task's output limit; it then runs without extended thinking."""
        model = model or self.settings.model
        return self.client.beta.messages.parse(
            model=model,
            max_tokens=lean or self.settings.max_tokens,
            system=self._system(system),
            thinking={"type": "disabled"} if lean else {"type": "adaptive"},
            output_config={"effort": effort},
            output_format=schema,
            messages=[{"role": "user", "content": prompt}],
            **self._fallback_args(model),
        )

    def _finish_structured(self, response, schema, model=None):
        model = model or self.settings.model
        self._charge(schema.__name__, model, response.usage)
        self._check_stop(response)
        parsed = response.parsed_output
        if parsed is None:
            raise LLMError(f"No structured output for {schema.__name__} (request {response._request_id}).")
        log.info("structured %s on %s: %s in / %s out tokens", schema.__name__, model,
                 response.usage.input_tokens, response.usage.output_tokens)
        return parsed

    def research(self, *, system: str, prompt: str, effort: str, task: str = "research") -> str:
        if self.out_of_credit:
            raise OutOfCredit()
        try:
            return self._research(system=system, prompt=prompt, effort=effort, task=task)
        except Exception as exc:
            self._no_credit(exc)
            raise

    def _research(self, *, system: str, prompt: str, effort: str, task: str = "research") -> str:
        model, effort = self.route(task, effort)
        tools = LIGHT_WEB_TOOLS if task == "account_research" else WEB_TOOLS
        messages: list[dict] = [{"role": "user", "content": prompt}]
        for _ in range(MAX_PAUSE_RESUMES + 1):
            with activity.waiting("Claude", "web research"):
                response = self.client.beta.messages.create(
                    model=model,
                    max_tokens=self.settings.max_tokens,
                    system=self._system(system),
                    thinking={"type": "adaptive"},
                    output_config={"effort": effort},
                    tools=tools,
                    messages=messages,
                    **self._fallback_args(model),
                )
            self._charge(task, model, response.usage)
            if response.stop_reason == "pause_turn":
                # A long server-tool turn paused; send it back so the server continues.
                messages = [*messages, {"role": "assistant", "content": response.content}]
                continue
            self._check_stop(response)
            text = "\n".join(b.text for b in response.content if b.type == "text").strip()
            if not text:
                raise LLMError(f"Research returned no text (request {response._request_id}).")
            return text
        raise LLMError("Research kept pausing; raise MAX_PAUSE_RESUMES or narrow the task.")

    @staticmethod
    def _check_stop(response) -> None:
        if response.stop_reason == "refusal":
            details = getattr(response, "stop_details", None)
            category = getattr(details, "category", None) if details else None
            raise LLMError(f"Model declined the request (category: {category}).")
        if response.stop_reason == "max_tokens":
            raise LLMError("Output hit max_tokens; raise GTM_MAX_TOKENS or split the task.")
