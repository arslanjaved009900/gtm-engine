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
from typing import Protocol, TypeVar

import anthropic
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
MAX_PAUSE_RESUMES = 6


class LLMError(RuntimeError):
    """The model did not produce a usable answer (refusal, truncation, bad output)."""


class LLM(Protocol):
    def structured(self, *, system: str, prompt: str, schema: type[T], effort: str) -> T: ...

    def research(self, *, system: str, prompt: str, effort: str) -> str: ...


# US$ per million tokens for the default model (claude-opus-5-5), used to report spend on the
# GTM Engine Overview page. Cache writes are 1.25x input; web searches are $10 per 1,000.
PRICE_PER_MTOK = {"input": 4.00, "output": 20.00, "cache_read": 0.20, "cache_write": 5.00}
PRICE_PER_SEARCH = 0.01


def usage_cost(usage) -> float:
    """Approximate US$ cost of one response's usage."""
    if usage is None:
        return 0.0
    tok = lambda name: getattr(usage, name, 0) or 0  # noqa: E731
    cost = (tok("input_tokens") * PRICE_PER_MTOK["input"] + tok("output_tokens") * PRICE_PER_MTOK["output"]
            + tok("cache_read_input_tokens") * PRICE_PER_MTOK["cache_read"]
            + tok("cache_creation_input_tokens") * PRICE_PER_MTOK["cache_write"]) / 1_000_000
    server = getattr(usage, "server_tool_use", None)
    searches = getattr(server, "web_search_requests", 0) or 0 if server is not None else 0
    return cost + searches * PRICE_PER_SEARCH


class ClaudeLLM:
    def __init__(self, settings: Settings, client: anthropic.Anthropic | None = None):
        self.settings = settings
        self.cost_usd = 0.0       # running total for this object, reported per job
        # Zero-arg client: ANTHROPIC_API_KEY, ANTHROPIC_AUTH_TOKEN or an `ant auth login` profile.
        self.client = client or anthropic.Anthropic(timeout=settings.request_timeout_s)

    def _system(self, system: str) -> list[dict]:
        # Agent instructions are stable per agent, so mark them cacheable.
        return [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]

    def structured(self, *, system: str, prompt: str, schema: type[T], effort: str) -> T:
        with activity.waiting("Claude", schema.__name__):
            response = self._parse(system, prompt, schema, effort)
        return self._finish_structured(response, schema)

    def _parse(self, system, prompt, schema, effort):
        return self.client.beta.messages.parse(
            model=self.settings.model,
            max_tokens=self.settings.max_tokens,
            system=self._system(system),
            thinking={"type": "adaptive"},
            output_config={"effort": effort},
            output_format=schema,
            betas=[FALLBACK_BETA],
            fallbacks="default",
            messages=[{"role": "user", "content": prompt}],
        )

    def _finish_structured(self, response, schema):
        self.cost_usd += usage_cost(response.usage)
        self._check_stop(response)
        parsed = response.parsed_output
        if parsed is None:
            raise LLMError(f"No structured output for {schema.__name__} (request {response._request_id}).")
        log.info("structured %s: %s in / %s out tokens", schema.__name__,
                 response.usage.input_tokens, response.usage.output_tokens)
        return parsed

    def research(self, *, system: str, prompt: str, effort: str) -> str:
        messages: list[dict] = [{"role": "user", "content": prompt}]
        for _ in range(MAX_PAUSE_RESUMES + 1):
            with activity.waiting("Claude", "web research"):
                response = self.client.beta.messages.create(
                    model=self.settings.model,
                    max_tokens=self.settings.max_tokens,
                    system=self._system(system),
                    thinking={"type": "adaptive"},
                    output_config={"effort": effort},
                    tools=WEB_TOOLS,
                    betas=[FALLBACK_BETA],
                    fallbacks="default",
                    messages=messages,
                )
            self.cost_usd += usage_cost(response.usage)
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
